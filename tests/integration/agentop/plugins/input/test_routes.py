import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentop import harnesses
from agentop.api import create_app
from agentop.core.tmux import CapturePane, Session
from agentop.harnesses.base import Harness
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import DEFAULT_ROOT, PluginHost
from tests.support.fixtures import signed_in
from tests.support.service import AUTH, TOKEN, QuietStream


class RecordingAgent(Harness):
    name = "recording"

    def __init__(self, calls):
        self.calls = calls

    def send_text(self, session, text):
        self.calls.append(("text", session, text))

    # The context the fake conversation holds: (tokens, window), or None when unknown.
    usage = None
    conversation = "conv-1"

    def conversation_id(self, pid):
        return self.conversation

    def transcript_files(self, session_id, root=None):
        return (Path("/t"), [Path(f"/t/{session_id}.jsonl")]) if session_id else (None, [])

    def context_tokens(self, path):
        return RecordingAgent.usage


def row(session_id, **fields):
    return {
        "id": session_id,
        "tool": "recording",
        "status": "running",
        "managed": True,
        "owner": None,
        "tmux": {"session": f"tmux-{session_id}", "clients": 0},
        **fields,
    }


@pytest.fixture
def calls(monkeypatch):
    calls = []
    monkeypatch.setattr(harnesses, "AGENTS", [*harnesses.AGENTS, RecordingAgent(calls)])
    monkeypatch.setattr(Session, "send_keys", staticmethod(lambda name, *keys: calls.append(("keys", name, *keys))))
    monkeypatch.setattr(Session, "leave_mode", staticmethod(lambda name: calls.append(("leave", name))))
    return calls


@pytest.fixture
def client(tmp_path, calls):
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "input", root / "input")
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "home")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as test_client:
        assert test_client.post("/api/v3/plugin/input/enable", headers=AUTH).status_code == 200
        store.set_rows(
            {
                "one": row("one"),
                "outside": row("outside", managed=False),
                "dialogue": row("dialogue", readonly=True),
                "gone": row("gone", status="exited", tmux=None),
            }
        )
        yield test_client


def test_a_prompt_is_typed_the_way_the_tool_takes_a_paste(client, calls):
    r = client.post("/api/v3/plugin/input/sessions/one/prompt", json={"text": "line one\nline two"}, headers=AUTH)
    assert r.status_code == 200
    assert calls == [("leave", "tmux-one"), ("text", "tmux-one", "line one\nline two")]


def test_an_empty_prompt_presses_enter(client, calls):
    assert client.post("/api/v3/plugin/input/sessions/one/prompt", json={"text": "  "}, headers=AUTH).status_code == 200
    assert calls == [("leave", "tmux-one"), ("keys", "tmux-one", "Enter")]


def test_keys_come_from_a_fixed_set(client, calls):
    r = client.post("/api/v3/plugin/input/sessions/one/keys", json={"keys": ["escape", "3", "shift-tab"]}, headers=AUTH)
    assert r.status_code == 200
    assert calls == [("leave", "tmux-one"), ("keys", "tmux-one", "Escape", "3", "BTab")]
    r = client.post("/api/v3/plugin/input/sessions/one/keys", json={"keys": ["kill-server"]}, headers=AUTH)
    assert r.status_code == 422
    assert len(calls) == 2


@pytest.mark.parametrize("session, status", [("nope", 404), ("outside", 409), ("dialogue", 409), ("gone", 409)])
def test_only_a_running_session_agentop_started(client, calls, session, status):
    assert client.post(f"/api/v3/plugin/input/sessions/{session}/prompt", json={"text": "hi"}, headers=AUTH).status_code == status
    assert client.post(f"/api/v3/plugin/input/sessions/{session}/keys", json={"keys": ["enter"]}, headers=AUTH).status_code == status
    assert calls == []


def test_needs_a_token(client, calls):
    assert client.post("/api/v3/plugin/input/sessions/one/prompt", json={"text": "hi"}).status_code == 401
    assert calls == []


def test_the_check_route_passes_while_reception_is_off(client, calls):
    client.patch("/api/v3/plugin/input/sessions/one/reception", json={"enabled": False}, headers=AUTH)
    r = client.post("/api/v3/plugin/input/sessions/one/check", json={"text": "a long prompt about something else entirely"}, headers=AUTH)
    assert r.status_code == 200
    assert r.json()["verdict"] == "pass"
    assert client.get("/api/v3/plugin/input/sessions/one/reception", headers=AUTH).json() == {"enabled": False, "default": True}
    r = client.patch("/api/v3/plugin/input/sessions/one/reception", json={"enabled": True}, headers=AUTH)
    assert r.json()["enabled"] is True
    assert client.post("/api/v3/plugin/input/sessions/nope/check", json={"text": "x"}, headers=AUTH).status_code == 404


def test_clear_and_send_clears_first_then_types_the_prompt(client, calls, monkeypatch):
    monkeypatch.setattr(CapturePane, "screen", staticmethod(lambda name: "same"))
    r = client.post(
        "/api/v3/plugin/input/sessions/one/prompt", json={"text": "new work", "clear": True, "check": "abc"}, headers=AUTH
    )
    assert r.status_code == 200
    assert [c for c in calls if c[0] == "text"] == [("text", "tmux-one", "/clear"), ("text", "tmux-one", "new work")]


@pytest.mark.parametrize("usage, warn, percent", [
    ((120_000, 200_000), False, 60.0),
    ((120_001, 200_000), True, 60.0005),
    ((155_040, 258_400), False, 60.0),
    ((155_041, 258_400), True, 100 * 155_041 / 258_400),
    ((199_000, 200_000), True, 99.5),
    ((1_000, 200_000), False, 0.5),
])
def test_the_context_warning_is_strictly_above_60_percent_in_whole_tokens(client, monkeypatch, usage, warn, percent):
    monkeypatch.setattr(RecordingAgent, "usage", usage)
    r = client.get("/api/v3/plugin/input/sessions/one/context", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"tokens": usage[0], "window": usage[1], "percent": percent, "warn_above": 60, "warn": warn}


@pytest.mark.parametrize("case", ["no transcript usage", "cleared, no conversation yet"])
def test_unknown_or_cleared_usage_gives_no_warning(client, monkeypatch, case):
    if case == "no transcript usage":
        monkeypatch.setattr(RecordingAgent, "usage", None)
    else:
        monkeypatch.setattr(RecordingAgent, "usage", (190_000, 200_000))
        monkeypatch.setattr(RecordingAgent, "conversation", None)
    r = client.get("/api/v3/plugin/input/sessions/one/context", headers=AUTH)
    assert r.json() == {"tokens": None, "window": None, "percent": None, "warn_above": 60, "warn": False}
    assert client.get("/api/v3/plugin/input/sessions/outside/context", headers=AUTH).status_code == 409
