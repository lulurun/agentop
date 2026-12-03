"""Authenticated bound-client routing, replay rejection, and normal PTY input frames."""
import asyncio
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from agentop.service.api.context import Context
from agentop.service.config import Settings
from agentop.service.identity import Identity
from agentop.service.routes import create_v2_app
from agentop.service.store import SessionStore
from agentop.service import terminal
from tests.conftest import signed_in


def envelope(**changes):
    return {"version": 1, "id": f"{int(time.time() * 1000)}-{secrets.token_urlsafe(16)}",
            "source": "source", "method": "getHosts", "arguments": [], **changes}


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    store = SessionStore()
    store._sessions = {"source": {"id": "source", "managed": True, "status": "running"}}
    ctx = Context(Settings(), Identity("service-secret", "iid", "test"), store, clients=signed_in("client-secret"))
    monkeypatch.setattr("agentop.service.api.sockets.Session.has", lambda name: True)
    async def bridge(ws, name, cols, rows, readonly, *, control):
        await ws.send_json({"type": "ready"})
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("text"):
                await control(json.loads(message["text"]))
    monkeypatch.setattr(terminal, "bridge", bridge)
    with TestClient(create_v2_app(ctx), client=("127.0.0.1", 1000)) as client:
        yield client, ctx


def attach(client, instance="instance-a-123456789"):
    ticket = client.post("/tickets", headers={"Authorization": "Bearer client-secret"},
                         json={"purpose": "terminal", "session_id": "source"}).json()["ticket"]
    return client.websocket_connect(f"/ws/sessions/source/terminal?ticket={ticket}&instance={instance}")


def submit(client, body):
    return client.post("/client-calls", headers={"Authorization": "Bearer client-secret"}, json=body)


def test_exact_socket_result_and_durable_replay_rejection(service):
    client, ctx = service
    with attach(client) as ws, ThreadPoolExecutor() as pool:
        assert ws.receive_json()["type"] == "ready"
        body = envelope()
        pending = pool.submit(submit, client, body)
        request = ws.receive_json()
        assert request["method"] == "getHosts" and request["source"] == "source"
        ws.send_json({"type": "client-result", "id": request["id"], "result": {"status": "ok", "value": [{"name": "Desk"}]}})
        assert pending.result(timeout=3).json() == {"status": "ok", "value": [{"name": "Desk"}]}
        assert submit(client, body).status_code == 409
    assert not ctx.client_calls.routes


def test_competing_instances_fail_without_dispatch_and_disconnect_is_unknown(service):
    client, _ = service
    with attach(client, "first-instance-12345") as first, attach(client, "other-instance-12345") as other:
        assert first.receive_json()["type"] == other.receive_json()["type"] == "ready"
        response = submit(client, envelope())
        assert response.status_code == 409 and "Multiple" in response.json()["detail"]
    with ThreadPoolExecutor() as pool:
        with attach(client) as ws:
            ws.receive_json()
            pending = pool.submit(submit, client, envelope())
            ws.receive_json()
        assert pending.result(timeout=3).json()["status"] == "unknown"


def test_auth_malformed_source_and_oversize_rejection(service):
    client, _ = service
    assert client.post("/client-calls", json=envelope()).status_code == 401
    assert client.post("/client-calls", headers={"Authorization": "Bearer service-secret"}, json=envelope()).status_code == 401
    for change in [{"method": "__proto__.eval"}, {"arguments": {}}, {"version": True}, {"version": 2}, {"id": "old"}, {"extra": True}]:
        assert submit(client, envelope(**change)).status_code == 422
    assert submit(client, envelope(source="spoofed")).status_code == 409
    assert submit(client, envelope(arguments=["x" * 600_000])).status_code == 413
    assert submit(client, envelope()).status_code == 409


def test_input_frames_acknowledge_bytes_once_and_reject_readonly(monkeypatch):
    written = []
    async def write(fd, data):
        written.append(data)
    monkeypatch.setattr(terminal, "_write_all", write)
    class Socket:
        def __init__(self):
            self.frames = [{"type": "websocket.receive", "text": json.dumps({"type": "input", "id": "one", "data": "日本語 🧪\n$(literal)"})}] * 2
            self.sent = []
        async def receive(self):
            return self.frames.pop(0) if self.frames else {"type": "websocket.disconnect"}
        async def send_json(self, frame):
            self.sent.append(frame)
    socket = Socket()
    asyncio.run(terminal._socket_to_pty(socket, 1, None, False, "session"))
    assert written == ["日本語 🧪\n$(literal)".encode()]
    assert [frame["status"] for frame in socket.sent] == ["accepted", "rejected"]
    socket = Socket()
    asyncio.run(terminal._socket_to_pty(socket, 1, None, True, "session"))
    assert all(frame["status"] == "rejected" for frame in socket.sent)
    assert len(written) == 1


def test_a_reused_source_identity_cannot_use_the_old_attachment(service):
    client, ctx = service
    with attach(client) as ws:
        ws.receive_json()
        ctx.store._sessions["source"]["created_at"] = 123
        assert submit(client, envelope()).status_code == 409


def test_a_competing_route_cannot_supply_an_inflight_result():
    from agentop.service.client_calls import ClientCalls

    async def check():
        calls = ClientCalls()
        bound = calls.attach("source", "client", "instance", None)
        competing = calls.attach("source", "client", "other-instance", None)
        future = asyncio.get_running_loop().create_future()
        bound.pending["request"] = future
        calls.complete(competing, {"id": "request", "result": {"status": "ok", "value": "spoofed"}})
        assert not future.done()
        calls.complete(bound, {"id": "request", "result": {"status": "ok", "value": "bound"}})
        assert (await future)["value"] == "bound"
    asyncio.run(check())
