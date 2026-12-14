from __future__ import annotations

import json
import shutil
import sys
import time

import pytest
from fastapi.testclient import TestClient

from agentop import harnesses
from agentop.api import create_app
from agentop.harnesses.claude import ClaudeHarness
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import DEFAULT_ROOT, PluginHost
from tests.support.fixtures import signed_in
from tests.support.memory import home
from tests.support.memory_summaries import answer
from tests.support.service import AUTH, TOKEN, QuietStream

__all__ = ["home"]


@pytest.fixture
def client(tmp_path, home, monkeypatch):
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "memory", root / "memory")
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "state"))
    # The plugin loads its own copy of the module, so the sources are moved through HOME.
    monkeypatch.setenv("HOME", str(home))
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "flags")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as test_client:
        yield test_client


def test_the_plugin_sweeps_at_start_and_on_request(client, tmp_path, home):
    deadline = time.time() + 5
    while time.time() < deadline:
        status = client.get("/api/v3/plugin/memory/status", headers=AUTH).json()
        if status["last_sweep"]:
            break
        time.sleep(0.05)
    assert status["files"] == 3
    assert status["folder"] == str(tmp_path / "flags" / "plugins" / "memory" / "archive")

    (home / ".codex" / "sessions" / "2026" / "rollout-2.jsonl").write_text("{}\n")
    status = client.post("/api/v3/plugin/memory/sweep", headers=AUTH).json()
    assert status["files"] == 4
    assert status["last_sweep"]["copied"] == 1


def test_the_plugin_offers_its_archive_while_it_is_on(client, tmp_path):
    from agentop.core import transcripts

    folder = tmp_path / "flags" / "plugins" / "memory" / "archive"
    assert transcripts.archive_roots() == [folder]
    assert client.post("/api/v3/plugin/memory/disable", headers=AUTH).status_code == 200
    assert transcripts.archive_roots() == []


def test_the_plugin_searches_what_it_has_recorded(client, home):
    log = home / ".claude" / "projects" / "-proj" / "s1.jsonl"
    record = {"type": "user", "uuid": "u9", "sessionId": "s1", "message": {"role": "user", "content": "the atama link"}}
    log.write_text(json.dumps(record) + "\n")
    client.post("/api/v3/plugin/memory/sweep", headers=AUTH)
    hits = client.get("/api/v3/plugin/memory/search", params={"q": "atama"}, headers=AUTH).json()
    assert [h["snippet"] for h in hits] == ["the atama link"]
    messages = client.get("/api/v3/plugin/memory/conversation", params={"session": "s1"}, headers=AUTH).json()
    assert [m["text"] for m in messages] == ["the atama link"]


def ask(client, path, **params):
    return client.get(f"/api/v3/plugin/memory/{path}", params=params, headers=AUTH).json()


def say(log, *records):
    log.write_text(
        "".join(
            json.dumps({"type": "user", "uuid": uuid, "sessionId": "s1", "message": {"role": "user", "content": text}}) + "\n"
            for uuid, text in records
        )
    )


def start(tmp_path, monkeypatch, home):
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "memory", root / "memory")
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(home))
    # One message is too few to summarize, and no installed tool is there to be asked.
    monkeypatch.setattr(harnesses, "AGENTS", [Writer()])
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "flags")
    return TestClient(create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN)))


@pytest.mark.parametrize("swept", ["before_the_rewrite", "after_the_rewrite"])
def test_the_plugin_follows_a_rewritten_transcript(tmp_path, monkeypatch, home, swept):
    log = home / ".claude" / "projects" / "-proj" / "s1.jsonl"
    say(log, ("u1", "nearby?"))
    if swept == "after_the_rewrite":
        say(log, ("u9", "the atama link, longer than the first"))
    with start(tmp_path, monkeypatch, home) as client:
        # This sweep returns once the archive and the table are up to date, whatever the start-up sweep did.
        client.post("/api/v3/plugin/memory/sweep", headers=AUTH)
        expected = ["the atama link, longer than the first"]
        if swept == "before_the_rewrite":
            assert [h["snippet"] for h in ask(client, "search", q="nearby")] == ["nearby?"]
            say(log, ("u9", "the atama link, longer than the first"))
            client.post("/api/v3/plugin/memory/sweep", headers=AUTH)
            expected.append("nearby?")
        assert [h["snippet"] for h in ask(client, "search", q="atama")] == ["the atama link, longer than the first"]
        assert sorted(m["text"] for m in ask(client, "conversation", session="s1")) == sorted(expected)


class Writer(ClaudeHarness):
    """Claude, answering every summary request the same way."""

    ask_model = "fake"
    executable = sys.executable

    def ask_cmd(self, system):
        return ["true"]

    def ask(self, prompt, system, cwd, timeout=180, stop=lambda: False):
        return answer(summary="A friend's restaurant recommendation.")


@pytest.fixture
def plugin_client(tmp_path, monkeypatch):
    home = tmp_path / "home"
    log = home / ".claude" / "projects" / "-proj" / "s1.jsonl"
    log.parent.mkdir(parents=True)
    records = [
        {"type": "user", "uuid": "u1", "sessionId": "s1", "timestamp": "2026-01-01T00:00:00Z",
         "message": {"role": "user", "content": "where should we eat"}},
        {"type": "assistant", "uuid": "a1", "sessionId": "s1", "timestamp": "2026-01-01T00:00:05Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Sushi Dai, before 6am"}]}},
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in records))
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "memory", root / "memory")
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(harnesses, "AGENTS", [Writer()])

    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "flags")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as client:
        yield client


def wait_for(client, check, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = client.get("/api/v3/plugin/memory/status", headers=AUTH).json()
        if check(status):
            return status
        time.sleep(0.05)
    raise AssertionError(f"not reached: {status}")


def test_the_plugin_summarizes_after_its_sweep_and_finds_the_session(plugin_client):
    status = wait_for(plugin_client, lambda s: s["summaries"]["summaries"] == 1)
    assert status["summaries"]["enabled"] and status["summaries"]["by"] == "claude fake"
    hits = plugin_client.get("/api/v3/plugin/memory/search/sessions", params={"q": "restaurant"}, headers=AUTH).json()
    assert [h["session"] for h in hits] == ["s1"]
    summary = plugin_client.get("/api/v3/plugin/memory/summary", params={"session": "s1"}, headers=AUTH).json()
    assert summary["title"] == "Lunch plans"


def test_the_app_lists_recent_sessions_and_finds_them_by_their_mentions(plugin_client):
    wait_for(plugin_client, lambda s: s["summaries"]["summaries"] == 1)
    recent = plugin_client.get("/api/v3/plugin/memory/sessions", headers=AUTH).json()
    assert [(r["session"], r["title"]) for r in recent] == [("s1", "Lunch plans")]
    found = plugin_client.get("/api/v3/plugin/memory/recall", params={"q": "before 6am"}, headers=AUTH).json()
    assert [(h["session"], h["mentions"], h["title"]) for h in found["sessions"]] == [("s1", 1, "Lunch plans")]
    assert [m["session"] for m in found["messages"]] == ["s1"]


def test_summaries_can_be_turned_off(plugin_client):
    status = plugin_client.patch("/api/v3/plugin/memory/summaries", json={"enabled": False}, headers=AUTH).json()
    assert status["summaries"]["enabled"] is False
    status = plugin_client.get("/api/v3/plugin/memory/status", headers=AUTH).json()
    assert status["summaries"]["enabled"] is False


def test_the_app_searches_and_notes_a_miss(plugin_client):
    wait_for(plugin_client, lambda s: s["summaries"]["summaries"] == 1)
    found = plugin_client.get("/api/v3/plugin/memory/recall", params={"q": "sushi"}, headers=AUTH).json()
    assert [m["session"] for m in found["messages"]] == ["s1"]
    plugin_client.get("/api/v3/plugin/memory/recall", params={"q": "ramen"}, headers=AUTH)
    added = plugin_client.post("/api/v3/plugin/memory/misses", json={"looked_for": "the ramen shop"}, headers=AUTH)
    assert added.status_code == 200 and added.json()["tried"] == ["sushi", "ramen"]
    bad = plugin_client.post("/api/v3/plugin/memory/misses", json={"looked_for": "x", "kind": "maybe"}, headers=AUTH)
    assert bad.status_code == 400
    status = plugin_client.get("/api/v3/plugin/memory/status", headers=AUTH).json()
    assert status["recall"]["searches"] == 2 and status["recall"]["empty"] == 1 and status["recall"]["misses"] == 1
    misses = plugin_client.get("/api/v3/plugin/memory/misses", headers=AUTH).json()
    assert [m["looked_for"] for m in misses] == ["the ramen shop"]


def test_a_session_has_its_details_and_summary(plugin_client):
    wait_for(plugin_client, lambda s: s["summaries"]["summaries"] == 1)
    found = plugin_client.get("/api/v3/plugin/memory/session", params={"session": "s1"}, headers=AUTH).json()
    assert found["tool"] == "claude" and found["messages"] == 2
    assert found["first_at"] < found["last_at"] and found["summary"]["title"] == "Lunch plans"
    assert plugin_client.get("/api/v3/plugin/memory/session", params={"session": "nope"}, headers=AUTH).json() is None


def test_a_database_that_cannot_be_set_up_fails_the_plugin(tmp_path, monkeypatch, home):
    database = tmp_path / "flags" / "plugins" / "memory" / "messages.sqlite"
    database.parent.mkdir(parents=True)
    database.write_text("not a database, " * 100)
    with start(tmp_path, monkeypatch, home) as client:
        deadline = time.time() + 5
        while time.time() < deadline:
            plugin = next(p for p in client.get("/api/v3/plugin/list", headers=AUTH).json() if p["id"] == "memory")
            if plugin["state"] == "failed":
                break
            time.sleep(0.05)
        assert plugin["state"] == "failed" and "file is not a database" in plugin["error"]
