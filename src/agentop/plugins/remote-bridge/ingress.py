"""Private Unix ingress with one server-assigned request ID per connection."""
from __future__ import annotations

import asyncio
import fcntl
import os
import secrets
import stat
from contextlib import suppress

from fastapi import HTTPException

from agentop.service.local_peer import check_peer_credentials, source_terminal

from .protocol import IO_SECONDS, MAX_CLIENTS, MAX_FRAME, frame, read_frame, socket_path


async def serve(bridge):
    try:
        check_peer_credentials()
    except OSError as exc:
        raise RuntimeError(f"Remote bridge cannot verify local Unix socket peers: {exc}") from exc

    path = socket_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("Remote bridge socket directory must be private")

    clients = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        if len(clients) >= MAX_CLIENTS:
            writer.close()
            return
        clients.add(task)
        request = lease = disconnect = None
        outcome = None
        try:
            async with asyncio.timeout(IO_SECONDS):
                terminal = await asyncio.to_thread(source_terminal, writer.get_extra_info("socket"))
                session = bridge.source_session(terminal) if terminal else None
                if session is None:
                    raise HTTPException(403, "unverified_source_session")
                lease = bridge.bound(session)
                if lease is None:
                    raise HTTPException(409, "no_bound_client")
                request_id = secrets.token_urlsafe(32)
                writer.write(frame({"status": "ready", "request_id": request_id}))
                await writer.drain()
                message = read_frame(await reader.readline())
                payload = message.get("payload")
                if message.get("request_id") != request_id or not isinstance(payload, dict):
                    raise ValueError("Invalid submission")
                frame(payload)  # Reject JSON values that cannot be forwarded.
                request = bridge.submit(lease, request_id, payload)
            disconnect = asyncio.create_task(reader.read(1))
            await asyncio.wait((request.result, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if not request.result.done():
                return
            outcome = request.result.result()
        except HTTPException as exc:
            outcome = {"status": "failed", "reason": exc.detail}
        except (TimeoutError, TypeError, ValueError, RecursionError):
            outcome = {"status": "failed", "reason": "invalid_or_incomplete_submission"}
        except OSError:
            return
        except asyncio.CancelledError:
            outcome = request.result.result() if request and request.result.done() else {
                "status": "failed", "reason": "bridge_disabled_or_stopped",
            }
        finally:
            if disconnect:
                disconnect.cancel()
            if request and lease.request is request:
                bridge.finish(lease, "source_disconnected")
            clients.discard(task)
            if outcome is None:
                writer.close()

        try:
            writer.write(frame(outcome))
            await asyncio.wait_for(writer.drain(), timeout=IO_SECONDS)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()

    lock_fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with suppress(FileNotFoundError):
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise RuntimeError("Remote bridge ingress path is occupied")
            path.unlink()
        server = await asyncio.start_unix_server(handle, str(path), limit=MAX_FRAME)
        try:
            async with server:
                path.chmod(0o600)
                bridge.running = True
                try:
                    while True:
                        await asyncio.sleep(1)
                        bridge.sweep()
                finally:
                    bridge.stop()
                    server.close()
                    pending = tuple(clients)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
        finally:
            path.unlink(missing_ok=True)
    finally:
        os.close(lock_fd)
