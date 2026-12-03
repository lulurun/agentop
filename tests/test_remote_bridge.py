"""Private browser leases and local peer ingress, using isolated tmux."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection

from agentop import tmux
from agentop.service.api.transport import encrypted_or_loopback
from agentop.service.app import create_app
from agentop.service.config import Settings
from agentop.service.identity import Identity
from agentop.service.plugins import DEFAULT_ROOT, PluginHost
from tests.conftest import signed_in
from tests.test_plugins import QuietStore

ROOT = "/api/v2"
BRIDGE = ROOT + "/plugins/remote-bridge/sessions/sid"
ADMIN = ROOT + "/plugins/remote-bridge"
OWNER = {"Authorization": "Bearer owner"}


def eventually(fn):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(0.025)
    raise AssertionError("Bridge condition timed out")


@pytest.fixture
def service(tmux_server, tmp_path):
    assert tmux.Session.new("source", str(tmp_path))
    store = QuietStore()
    store.set_rows({"sid": {
        "id": "sid", "managed": True, "status": "running", "tmux": {"session": "source"},
    }})
    clients = signed_in("owner")
    _, other = clients.add("other", 3600, None)
    host = PluginHost(store, roots=[DEFAULT_ROOT])
    app = create_app(Settings(), Identity("test", "test", "test"), store, host, clients=clients)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as http:
        yield http, {"Authorization": f"Bearer {other}"}, tmp_path


def enable(http):
    result = http.patch(ADMIN, headers=OWNER, json={"enabled": True})
    assert result.json()["state"] == "enabled", result.text
    path = importlib.import_module("agentop.plugins.remote-bridge.protocol").socket_path()
    eventually(path.exists)


def proof(http, headers=OWNER):
    response = http.post(ROOT + "/tickets", headers=headers, json={"purpose": "terminal", "session_id": "sid"})
    ticket = response.json()["ticket"]
    url = f"ws://127.0.0.1{ROOT}/ws/sessions/sid/terminal?attachment=true&ticket={ticket}"
    with http.websocket_connect(url) as terminal:
        offer = terminal.receive_json()
        assert offer["type"] == "attachment"
        terminal.receive_bytes()
        # Let the terminal handler finish before TestClient cancels its WebSocket task.
        assert tmux.run("detach-client", "-s", "source").returncode == 0
        while (message := terminal.receive()).get("bytes") is not None:
            pass
        assert json.loads(message["text"]) == {"type": "closed", "reason": "detached"}
        assert terminal.receive()["type"] == "websocket.close"
        return {"proof": offer["proof"]}


def bind(http):
    response = http.post(BRIDGE + "/attach", headers=OWNER, json=proof(http))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def start_source(tmp_path, *, terminal="source", claimed_pane=None, replay=None):
    output = tmp_path / f"result-{time.monotonic_ns()}.json"
    call = r"""
import importlib, json, socket, sys
from pathlib import Path

package = 'agentop.plugins.remote-bridge.'
payload = {'op': 'fake', 'text': '私的な prompt\n$HOME'}
if sys.argv[2]:
    p = importlib.import_module(package + 'protocol')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(p.socket_path()))
        with connection.makefile('rb') as reader:
            assert p.read_frame(reader.readline())['status'] == 'ready'
            connection.sendall(p.frame({'request_id': sys.argv[2], 'payload': payload}))
            outcome = p.read_frame(reader.readline())
else:
    outcome = importlib.import_module(package + 'client').submit(payload)
Path(sys.argv[1]).write_text(json.dumps(outcome))
"""
    argv = ["env", f"PYTHONPATH={Path('src').resolve()}", f"AGENTOP_HOME={os.environ['AGENTOP_HOME']}"]
    if claimed_pane:
        argv.append(f"TMUX_PANE={claimed_pane}")
    argv.extend([sys.executable, "-c", call, str(output), replay or ""])
    result = tmux.run("new-window", "-d", "-t", f"{terminal}:", shlex.join(argv), text=True)
    assert result.returncode == 0, result.stderr
    return lambda: json.loads(eventually(lambda: output.read_text() if output.is_file() else ""))


def claim(http, lease):
    response = http.post(BRIDGE + "/claim", headers=OWNER, json=lease)
    assert response.status_code == 200, response.text
    return response.json()


def finish_work(http, lease, work, action, **body):
    return http.post(f"{BRIDGE}/requests/{work['request_id']}/{action}", headers=OWNER, json={**lease, **body})


@pytest.mark.parametrize("scheme,host,peer,allowed", [
    ("http", "localhost", "127.0.0.1", True),
    ("ws", "[::1]", "::1", True),
    ("http", "remote.example", "127.0.0.1", False),
    ("ws", "127.0.0.1", "192.0.2.5", False),
    ("https", "remote.example", "192.0.2.5", True),
    ("wss", "remote.example", "192.0.2.5", True),
])
def test_transport_requires_encryption_outside_loopback(scheme, host, peer, allowed):
    connection = HTTPConnection({
        "type": "websocket" if scheme.startswith("ws") else "http",
        "scheme": scheme,
        "path": "/",
        "headers": [(b"host", host.encode())],
        "client": (peer, 50000),
    })
    assert encrypted_or_loopback(connection) is allowed


def test_verified_ingress_and_exclusive_private_attachment(service, monkeypatch):
    http, other, tmp_path = service
    plugins = http.get(ADMIN.rsplit("/", 1)[0], headers=OWNER).json()
    assert next(item for item in plugins if item["id"] == "remote-bridge")["state"] == "disabled"
    assert http.post(BRIDGE + "/claim", headers=OWNER, json={}).status_code == 404
    enable(http)
    assert start_source(tmp_path)()["reason"] == "no_bound_client"
    offer = proof(http)
    assert http.post(BRIDGE + "/attach", headers=other, json=offer).status_code == 403
    lease = http.post(BRIDGE + "/attach", headers=OWNER, json=offer).json()
    assert http.post(BRIDGE + "/attach", headers=OWNER, json=offer).status_code == 403
    assert http.post(BRIDGE + "/attach", headers=other, json=proof(http, other)).status_code == 409
    assert http.post(BRIDGE + "/attach", headers=OWNER, json=proof(http)).status_code == 409

    pane = tmux.Session.list_panes("source", "#{pane_id}")[0]
    assert tmux.Session.new("unmanaged", str(tmp_path))
    assert start_source(tmp_path, terminal="unmanaged", claimed_pane=pane)()["reason"] == "unverified_source_session"
    monkeypatch.setenv("TMUX_PANE", pane)
    submit = importlib.import_module("agentop.plugins.remote-bridge.client").submit
    assert submit({"text": "spoofed"}) == {"status": "failed", "reason": "unverified_source_session"}

    outcome = start_source(tmp_path)
    assert http.post(BRIDGE + "/claim", headers=other, json=lease).status_code == 403
    assert http.post(BRIDGE + "/claim", headers=OWNER, json={"capability": "a" * 43}).status_code == 403
    assert http.post(BRIDGE + "/claim", json=lease).status_code == 401
    assert http.post("http://remote.example" + BRIDGE + "/claim", headers=OWNER, json=lease).status_code == 403
    def concurrent_claim():
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: claim(http, lease), range(2)))
        claimed = [response for response in responses if response is not None]
        assert len(claimed) <= 1
        return claimed[0] if claimed else None

    work = eventually(concurrent_claim)
    assert work["payload"] == {"op": "fake", "text": "私的な prompt\n$HOME"}
    assert claim(http, lease) is None
    for action in ("dispatch", "receipt"):
        assert http.post(f"{BRIDGE}/requests/{work['request_id']}/{action}", headers=other, json={
            **lease, "status": "submitted", "reason": "submitted",
        }).status_code == 403

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: finish_work(http, lease, work, "dispatch").status_code, range(2)))
    assert sorted(results) == [200, 409]
    receipt = {"status": "submitted", "reason": "submitted"}
    assert finish_work(http, lease, work, "receipt", **receipt).status_code == 200
    assert finish_work(http, lease, work, "receipt", **receipt).status_code == 409
    assert outcome() == {**receipt, "request_id": work["request_id"]}
    assert start_source(tmp_path, replay=work["request_id"])()["reason"] == "invalid_or_incomplete_submission"
    assert claim(http, lease) is None


@pytest.mark.parametrize("action,phase,status,reason", [
    ("release", "claimed", "failed", "client_disconnected"),
    ("release", "dispatching", "unknown", "client_disconnected"),
    ("disable", "claimed", "failed", "bridge_disabled_or_stopped"),
    ("disable", "dispatching", "unknown", "bridge_disabled_or_stopped"),
])
def test_disconnect_disable_and_reconnect(service, action, phase, status, reason):
    http, _, tmp_path = service
    enable(http)
    lease = bind(http)
    outcome = start_source(tmp_path)
    work = eventually(lambda: claim(http, lease))
    if phase == "dispatching":
        assert finish_work(http, lease, work, "dispatch").status_code == 200
    if action == "release":
        assert http.post(BRIDGE + "/release", headers=OWNER, json=lease).status_code == 200
        assert claim(http, bind(http)) is None
    else:
        assert http.patch(ADMIN, headers=OWNER, json={"enabled": False}).json()["state"] == "disabled"
        assert http.post(BRIDGE + "/claim", headers=OWNER, json=lease).status_code == 404
        enable(http)
    assert outcome() == {"request_id": work["request_id"], "status": status, "reason": reason}
    assert http.post(BRIDGE + "/claim", headers=OWNER, json=lease).status_code == 403
    assert finish_work(http, lease, work, "dispatch").status_code == 403


def test_silent_disconnect_and_fresh_service_reject_old_dispatch():
    state = importlib.import_module("agentop.plugins.remote-bridge.state")

    async def exercise():
        now = 0

        def fresh():
            bridge = state.Bridge(lambda _: "source", lambda _: "sid", clock=lambda: now)
            bridge.running = True
            return bridge

        for dispatched in (False, True):
            bridge = fresh()
            lease = bridge.attach("sid", "owner", lambda _: True)
            request = bridge.submit(lease, "old", {"text": "private"})
            bridge.claim(lease)
            if dispatched:
                bridge.advance(lease, "old", "claimed").phase = "dispatching"
            now += 16
            bridge.sweep()
            assert request.result.result()["status"] == ("unknown" if dispatched else "failed")
            replacement = fresh()
            new = replacement.attach("sid", "owner", lambda _: True)
            with pytest.raises(HTTPException, match="No matching bridge lease"):
                replacement.authorize("sid", "owner", lease.capability)
            with pytest.raises(HTTPException, match="required state"):
                replacement.advance(new, "old", "claimed")

    asyncio.run(exercise())


@pytest.mark.parametrize("phase", ["queued", "claimed", "dispatching"])
def test_request_deadline_applies_even_while_client_heartbeats(phase):
    state = importlib.import_module("agentop.plugins.remote-bridge.state")

    async def exercise():
        now = 0
        bridge = state.Bridge(lambda _: "source", lambda _: "sid", clock=lambda: now)
        bridge.running = True
        lease = bridge.attach("sid", "owner", lambda _: True)
        request = bridge.submit(lease, "pending", {"operation": "send"})
        if phase != "queued":
            assert bridge.claim(lease)["request_id"] == request.id
        if phase == "dispatching":
            bridge.advance(lease, request.id, "claimed").phase = phase
        for now in (10, 20, 29):
            bridge.sweep()
            bridge.renew(lease)
            assert not request.result.done()

        now = 30
        assert bridge.authorize("sid", "owner", lease.capability) is lease
        assert request.result.result() == {
            "request_id": "pending",
            "status": "unknown" if phase == "dispatching" else "failed",
            "reason": "request_timed_out",
        }
        assert bridge.claim(lease) is None

    asyncio.run(exercise())


@pytest.mark.parametrize("endpoint", ["attach", "claim", "heartbeat", "release", "requests/abc/dispatch", "requests/abc/receipt"])
def test_bridge_http_bodies_are_bounded_and_validation_hides_secrets(service, endpoint):
    http, _, _ = service
    enable(http)
    path = f"{BRIDGE}/{endpoint}"
    limit = importlib.import_module("agentop.plugins.remote-bridge.protocol").MAX_FRAME

    def chunks():
        yield b'{"ignored":"'
        yield b"x" * (limit // 2)
        yield b"x" * (limit // 2)
        yield b'"}'

    response = http.post(path, headers=OWNER, content=chunks())
    assert response.status_code == 413
    assert http.post(path, content=chunks()).status_code == 401
    response = http.post(path, headers=OWNER, json={"proof": "private", "capability": "private"})
    assert response.status_code == 422
    assert "private" not in response.text


def start_cli(tmp_path, args, stdin=b""):
    source, output = tmp_path / "stdin.txt", tmp_path / "remote.json"
    source.write_bytes(stdin)
    command = ["env", f"PYTHONPATH={Path('src').resolve()}", sys.executable, "-m", "agentop.cli",
               "remote", *args, "--json"]
    result = tmux.run("new-window", "-d", "-t", "source:",
                      f"{shlex.join(command)} <{shlex.quote(str(source))} >{shlex.quote(str(output))}", text=True)
    assert result.returncode == 0, result.stderr
    return lambda: json.loads(eventually(lambda: output.read_text() if output.is_file() else ""))


@pytest.mark.parametrize("outcome", ["listed", "inline", "submitted", "stale", "unknown"])
def test_cli_stdin_discovery_and_resolved_receipts(service, outcome):
    http, _, tmp_path = service
    enable(http)
    lease = bind(http)
    target = {"connection": "Desk", "project": "work", "session": "build-1", "name": "build"}
    text = "私的な 🧪\r\n\t$(echo a); `echo b` | $HOME >file\n"
    if outcome == "listed":
        read = start_cli(tmp_path, ["list"])
    else:
        command = ["send", "--connection", "Desk", "--session", "work/build"]
        if outcome == "inline":
            read = start_cli(tmp_path, [*command, "--text", text])
        else:
            read = start_cli(tmp_path, [*command, "--stdin"], text.encode())
    work = eventually(lambda: claim(http, lease))
    if outcome == "listed":
        assert work["payload"] == {"operation": "list"}
        assert finish_work(http, lease, work, "dispatch").status_code == 409
        result = {"status": "listed", "reason": "listed", "inventory": {"connections": ["Desk"]}}
    else:
        assert work["payload"] == {"operation": "send", "connection": "Desk", "session": "build", "scope": "work", "text": text}
        assert finish_work(http, lease, work, "dispatch", target=target).json() == {"granted": True}
        assert finish_work(http, lease, work, "dispatch").status_code == 409
        if outcome == "unknown":
            assert http.post(BRIDGE + "/release", headers=OWNER, json=lease).status_code == 200
            assert read() == {"status": "unknown", "reason": "client_disconnected", "request_id": work["request_id"], "target": target}
            return
        result = {"status": "submitted", "reason": "submitted"} if outcome in ("inline", "submitted") else {
            "status": "failed", "reason": "stale_target",
        }
    assert finish_work(http, lease, work, "receipt", **result).status_code == 200
    received = read()
    assert {key: received[key] for key in ("status", "reason")} == {key: result[key] for key in ("status", "reason")}
    assert received["request_id"] == work["request_id"]
    assert "text" not in received and "capability" not in received
    if outcome == "listed":
        assert received["inventory"]["connections"] == ["Desk"]
    else:
        assert received["target"] == target


@pytest.mark.parametrize("stdin", [b"\xff", b"x" * 100_001, b"invalid\x1b[201~", b"  \n"])
def test_cli_rejects_invalid_stdin_before_ingress(service, stdin):
    http, _, tmp_path = service
    enable(http)
    lease = bind(http)
    read = start_cli(tmp_path, ["send", "--connection", "Desk", "--project", "work", "--stdin"], stdin)
    assert read() == {"status": "failed", "reason": "invalid_payload"}
    assert claim(http, lease) is None


def test_cli_file_is_read_on_source_and_delivered_to_bridge(service):
    http, _, tmp_path = service
    enable(http)
    lease = bind(http)
    path = tmp_path / "file $(literal); quote'.txt"
    text = "日本語 🧪\r\n$(literal)\n"
    path.write_bytes(text.encode())
    read = start_cli(tmp_path, ["send", "--connection", "Desk", "--project", "work", "--file", str(path)])
    work = eventually(lambda: claim(http, lease))
    assert work["payload"]["text"] == text
    assert str(path) not in json.dumps(work["payload"])
    target = {"connection": "Desk", "project": "work", "session": "build-1", "name": "build"}
    assert finish_work(http, lease, work, "dispatch", target=target).status_code == 200
    assert finish_work(http, lease, work, "receipt", status="submitted", reason="submitted").status_code == 200
    assert read()["status"] == "submitted"
