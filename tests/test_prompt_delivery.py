"""Guarded remote prompt delivery through an authenticated API and an isolated tmux pane."""
import importlib
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from agentop import ops, projects, registry, tmux
from agentop.agentclis.base import typing
from agentop.service.app import create_app
from agentop.service.config import Settings
from agentop.service.identity import Identity
from tests.conftest import signed_in
from tests.test_plugins import QuietStore
from tests.test_remote_bridge import eventually

API = "/api/v2"
AUTH = {"Authorization": "Bearer destination-client"}
READER = """
import os, sys, tty
tty.setraw(0)
if sys.argv[2] == "bracketed":
    print("\\x1b[?2004h", end="", flush=True)
with open(sys.argv[1], "wb", buffering=0) as output:
    while True:
        output.write(os.read(0, 4096))
"""


@pytest.fixture
def destination(fake_agents, tmp_path, monkeypatch):
    store = QuietStore()
    clients = signed_in("destination-client")
    app = create_app(Settings(), Identity("service-token", "dest", "Destination"), store, clients=clients)
    script = tmp_path / "record_prompt.py"
    script.write_text(READER)
    monkeypatch.setattr(fake_agents["fakeagent"], "matches", lambda _, cmd: str(script) in cmd)
    projects.create("work", "projects")
    projects.create("relay", projects.RELAY)

    def create(sid, name, project="work", bracketed=True):
        raw = tmp_path / f"{sid}.data"
        result = tmux.run("new-session", "-d", "-s", sid, shlex.join([
            sys.executable, str(script), str(raw), "bracketed" if bracketed else "plain",
        ]))
        assert result.returncode == 0, result.stderr
        eventually(raw.exists)
        registry.upsert_session(sid, {"display_name": name, "project": project, "managed": True, "created_at": 42.0})
        live = eventually(lambda: next((r for r in ops.get_sessions(with_meta=False) if r["name"] == sid), None))
        row = {"id": sid, "display_name": name, "status": "running", "project": project, "tool": "fakeagent",
               "pid": live["pid"], "created_at": 42.0, "managed": True, "tmux": {"session": sid}}
        store.set_rows({**{r["id"]: r for r in store.list()}, sid: row})
        return raw, row

    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as http:
        yield http, store, create, clients


def send(http, row, text="test", route="session", **kwargs):
    request_id = kwargs.get("request_id") or token_urlsafe(32)
    path = f"{API}/sessions/{row['id']}/submit-prompt/{request_id}"
    return http.post(path, headers=kwargs.get("headers", AUTH), json={
        "project": row["project"], "pid": row["pid"], "created_at": row["created_at"],
        "name": row["display_name"], "text": text, "route": route,
    })


def test_delivers_exact_bytes_and_confirmed_enter(destination):
    http, _, create, _ = destination
    other, _ = create("other-1", "build")
    raw, row = create("build-1", "build")
    text = "私的な 🧪\r\n\t$(echo a); `echo b` | $HOME >file\n"
    assert send(http, row, text).json() == {"status": "submitted"}
    expected = b"\x1b[200~" + text.encode() + b"\x1b[201~\r"
    assert eventually(lambda: raw.read_bytes() if raw.stat().st_size >= len(expected) else None) == expected
    assert not other.read_bytes()


def test_concurrent_and_replayed_submissions_reserve_before_terminal_input(destination):
    http, _, create, clients = destination
    raw, row = create("build-1", "build")
    other, second = create("build-2", "other")
    request_id = token_urlsafe(32)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: send(http, row, request_id=request_id), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert next(response for response in responses if response.is_success).json() == {"status": "submitted"}
    renewed = clients.authenticate("destination-client")
    _, token = clients.renew(renewed.id, 3600, "destination-client")
    assert send(http, second, request_id=request_id, headers={"Authorization": f"Bearer {token}"}).status_code == 409
    expected = b"\x1b[200~test\x1b[201~\r"
    assert eventually(raw.read_bytes) == expected
    assert not other.read_bytes()
    assert http.post(f"{API}/sessions/{row['id']}/submit-prompt", headers=AUTH, json={}).status_code == 404


def test_submission_reservations_expire_and_fail_closed_at_capacity(tmp_path, monkeypatch):
    delivery = importlib.import_module("agentop.service.api.prompt_delivery")
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    clock = 1000
    monkeypatch.setattr(delivery, "time", type("Clock", (), {"time": staticmethod(lambda: clock)}))
    monkeypatch.setattr(delivery, "MAX_RESERVATIONS", 2)
    request = token_urlsafe(32)
    delivery.reserve_submission("a", request)
    delivery.reserve_submission("b", request)
    with pytest.raises(HTTPException) as duplicate:
        delivery.reserve_submission("a", request)
    assert duplicate.value.status_code == 409
    with pytest.raises(HTTPException) as capacity:
        delivery.reserve_submission("a", token_urlsafe(32))
    assert capacity.value.status_code == 503
    clock += delivery.REPLAY_SECONDS
    delivery.reserve_submission("a", request)


def test_stale_target_revalidated_inside_typing_lock(destination, monkeypatch):
    http, store, create, _ = destination
    raw, row = create("build-1", "build")
    other, next_row = create("build-2", "build")
    importing = importlib.import_module("agentop.service.api.prompt_delivery")
    original = importing.get_agent
    called = []

    def get_agent(tool):
        called.append(tool)
        return original(tool)

    monkeypatch.setattr(importing, "get_agent", get_agent)
    with ThreadPoolExecutor(1) as pool:
        with typing(row["id"]):
            future = pool.submit(send, http, row)
            eventually(lambda: called)
            store.set_rows({row["id"]: {**row, "readonly": True}, next_row["id"]: next_row})
        assert future.result().json() == {"status": "rejected", "reason": "stale_target"}
    assert not raw.read_bytes() and not other.read_bytes()


def test_exited_agent_without_refresh_and_plain_pane_fail_closed(destination):
    http, _, create, _ = destination
    raw, row = create("plain-1", "plain", bracketed=False)
    assert send(http, row).json() == {"status": "rejected", "reason": "stale_target"}
    assert not raw.read_bytes()
    _, running = create("old-1", "old")
    tmux.Session.kill(running["id"])
    assert send(http, running).json() == {"status": "rejected", "reason": "stale_target"}


def test_project_uses_only_active_coordinator_or_recorded_paxton(destination):
    http, store, create, _ = destination

    def target(project):
        return http.get(f"{API}/projects/{project}/prompt-target", headers=AUTH).json()

    assert target("default")["reason"] == "default_has_no_coordinator"
    assert target("missing")["reason"] == "project_not_found"
    assert target("work")["reason"] == "no_coordinator"
    raw, legacy = create("coord-1", "Coordinator")
    assert target("work") == {"status": "resolved", "session": legacy["id"]}
    _, second = create("coord-2", "Coordinator")
    assert target("work")["reason"] == "ambiguous_target"
    assert send(http, legacy, route="project").json()["reason"] == "stale_target"
    assert not raw.read_bytes()
    store.set_rows({legacy["id"]: legacy, second["id"]: {**second, "status": "exited"}})
    assert send(http, legacy, "legacy", route="project").json() == {"status": "submitted"}
    decoy, _ = create("decoy-1", "Paxton", "relay")
    receiver, paxton = create("paxton-1", "Paxton", "relay")
    assert target("relay")["reason"] == "no_coordinator"
    relay = importlib.import_module("agentop.plugins.project-relay.relay")
    data = relay.state("relay")
    data["roles"]["paxton"] = {"session": paxton["id"], "ready": True}
    relay.save("relay", data)
    assert target("relay") == {"status": "resolved", "session": paxton["id"]}
    assert send(http, paxton, "Paxton", route="project").json() == {"status": "submitted"}
    assert b"Paxton" in eventually(receiver.read_bytes)
    assert not decoy.read_bytes()


def test_destination_requires_auth_transport_and_bounded_safe_text(destination):
    http, _, create, clients = destination
    raw, row = create("build-1", "build")
    assert send(http, row, headers={}).status_code == 401
    route = f"{API}/sessions/{row['id']}/submit-prompt/{token_urlsafe(32)}"
    assert http.post(f"http://remote.example{route}", headers=AUTH, json={}).status_code == 403
    for text in ("private\x1b[201~", "secret" * 17_000, "secret" * 100_000):
        result = send(http, row, text)
        assert result.status_code in (413, 422)
        assert "secret" not in result.text and "private" not in result.text
    clients.revoke_all()
    assert send(http, row).status_code == 401
    assert not raw.read_bytes()
