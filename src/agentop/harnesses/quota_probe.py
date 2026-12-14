"""Bounded, read-only runs of the tools' own quota commands. No model turn is sent."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable
from typing import Optional

TIMEOUT = 20.0


class Unavailable(RuntimeError):
    """The quota could not be read; the message is safe to record."""


def account_id(raw) -> Optional[str]:
    return hashlib.sha256(raw.encode()).hexdigest()[:12] if isinstance(raw, str) and raw else None


def clean(text) -> str:
    """A provider's error, short and without addresses."""
    return re.sub(r"[\w.+-]+@[\w.-]+", "<email>", " ".join(str(text).split()))[:200]


def _start(cmd: list[str], cwd: str, drop_env: Iterable[str]) -> subprocess.Popen:
    env = {k: v for k, v in os.environ.items() if k not in set(drop_env)}
    try:
        return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, errors="replace", cwd=cwd, env=env, start_new_session=True)
    except OSError as e:
        raise Unavailable(clean(f"did not run: {e}")) from None


def _end(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
    process.wait()


def output(cmd: list[str], drop_env: Iterable[str] = ()) -> str:
    """What one command printed, run in an empty folder."""
    with tempfile.TemporaryDirectory(prefix="agentop-quota-") as cwd:
        process = _start(cmd, cwd, drop_env)
        try:
            stdout, _ = process.communicate("", timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Unavailable(f"took over {TIMEOUT:g}s") from None
        finally:
            _end(process)
    if process.returncode:
        raise Unavailable(f"failed with exit code {process.returncode}")
    return stdout


def json_output(cmd: list[str], drop_env: Iterable[str] = ()) -> dict:
    try:
        value = json.loads(output(cmd, drop_env))
    except ValueError:
        raise Unavailable("answered something other than JSON") from None
    if not isinstance(value, dict):
        raise Unavailable("answered something other than a JSON object")
    return value


def rpc(cmd: list[str], methods: list[str]) -> list[dict]:
    """The reply to each JSON-RPC request, in order, from one stdio server."""
    with tempfile.TemporaryDirectory(prefix="agentop-quota-") as cwd:
        process = _start(cmd, cwd, ())
        lines: queue.Queue = queue.Queue()

        def read():
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + TIMEOUT

        def send(message):
            try:
                process.stdin.write(json.dumps(message) + "\n")
                process.stdin.flush()
            except OSError:
                raise Unavailable("closed its input") from None

        def call(number, method, **params):
            send({"id": number, "method": method, **params})
            while True:
                try:
                    line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
                except queue.Empty:
                    raise Unavailable(f"took over {TIMEOUT:g}s") from None
                if line is None:
                    raise Unavailable("exited without answering")
                try:
                    reply = json.loads(line)
                except ValueError:
                    continue
                if isinstance(reply, dict) and reply.get("id") == number and "method" not in reply:
                    return reply

        try:
            call(0, "initialize", params={"clientInfo": {"name": "agentop", "version": "1"}})
            send({"method": "initialized"})
            return [call(n, method, params={}) for n, method in enumerate(methods, 1)]
        finally:
            _end(process)
            reader.join(TIMEOUT)
            process.stdin.close()
            process.stdout.close()
