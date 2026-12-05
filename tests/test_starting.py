"""Sessions' start from a prompt: the probe's answer, the chooser, tidying, settings, and the launch route."""

import json
import threading
import time
from pathlib import Path

import pytest

from agentop import agentclis, starting
from agentop.core import records as registry
from agentop.agentclis.antigravity import AntigravityAgentCli
from agentop.agentclis.claude import ClaudeAgentCli
from agentop.agentclis.codex import CodexAgentCli

INSTALLED = ["claude", "codex", "antigravity"]
ORDER = ["codex", "claude", "antigravity"]


@pytest.fixture(autouse=True)
def listed(private_cli_catalogue):
    """Each tool lists what its builtin roster holds: Sessions offers only listed models."""
    tools = {agent.name: {"status": "ok", "models": [{"id": m.id, "label": m.label, "tier": m.tier}
                                                     for m in agent.builtin_models]}
             for agent in (ClaudeAgentCli(), CodexAgentCli(), AntigravityAgentCli())}
    private_cli_catalogue.write_text(json.dumps({"version": 1, "tools": tools}))
    return private_cli_catalogue


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "agentop"))
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def answer(**fields):
    base = {"title": "Fix the login bug", "name": "fix-login", "kind": "code", "tier": "complex", "tool": None,
            "model": None, "cwd": "none", "cwd_sure": True, "reason": "a bug"}
    return "Here it is:\n" + json.dumps({**base, **fields})


def test_an_answer_is_checked_and_a_bad_field_falls_back(tmp_path):
    repo = tmp_path / "api"
    repo.mkdir()
    got = starting.parse(answer(cwd=str(repo), tier="huge", kind="poem", name="Fix Login!"), [], INSTALLED)
    assert got["cwd"] == str(repo) and got["tier"] == "standard" and got["kind"] == "code" and got["name"] == "fix-login"
    assert starting.parse(answer(cwd=str(tmp_path / "missing")), [], INSTALLED)["cwd"] is None
    assert starting.parse(answer(cwd="none"), [], INSTALLED)["cwd"] == "none"
    with pytest.raises(ValueError):
        starting.parse("no json here", [], INSTALLED)


def test_a_named_tool_or_model_is_kept_only_when_real():
    assert starting.parse(answer(tool="agy"), [], INSTALLED)["tool"] == "antigravity"
    got = starting.parse(answer(model="Opus 5.5"), [], INSTALLED)
    assert (got["tool"], got["model"]) == ("claude", "claude-opus-5-5")
    # A model the given tool doesn't list goes to the tool that does.
    got = starting.parse(answer(tool="codex", model="Opus 5.5"), [], INSTALLED)
    assert (got["tool"], got["model"]) == ("claude", "claude-opus-5-5")
    assert starting.parse(answer(tool="codex", model="Opus 99"), [], INSTALLED)["model"] is None
    assert starting.parse(answer(tool="cursor"), [], INSTALLED)["tool"] is None
    assert starting.parse(answer(tool="codex"), [], ["claude"])["tool"] is None


def test_the_task_is_the_prompt_less_the_ask_for_a_session():
    asked = "please open a new session for dev agentop"
    assert starting.parse(answer(task=""), [], INSTALLED, asked)["task"] == ""
    assert starting.parse(answer(task="fix the login bug"), [], INSTALLED, "open codex to fix the login bug")["task"] == "fix the login bug"
    # No task, or one longer than the prompt, hands the prompt over as typed.
    assert starting.parse(answer(), [], INSTALLED, asked)["task"] == asked
    assert starting.parse(answer(task=asked + " and add tests"), [], INSTALLED, asked)["task"] == asked
    long = "x " * starting.TASK_CHARS
    assert starting.parse(answer(task="x"), [], INSTALLED, long)["task"] == long
    assert '"task": null' in starting.build_prompt(long, [], INSTALLED)


def quota(used):
    return [{"name": "5h", "used_percent": used, "resets_at": None}]


def test_the_chooser_takes_the_tier_on_the_tool_with_quota_left():
    full_codex = {"codex": quota(100.0), "claude": None, "antigravity": None}
    got = starting.choose("complex", INSTALLED, full_codex, ORDER)
    assert (got["tool"], got["model"]) == ("claude", "claude-opus-5-5")
    assert "codex at 100%" in got["why"] and got["why"].endswith("so claude")
    # Near ties go to the owner's order.
    got = starting.choose("light", INSTALLED, {"codex": quota(30.0), "claude": quota(25.0), "antigravity": None}, ORDER)
    assert (got["tool"], got["model"]) == ("codex", "gpt-6-luna")
    # A clear lead wins over the order.
    got = starting.choose("standard", INSTALLED, {"codex": quota(70.0), "claude": quota(10.0)}, ORDER)
    assert got["tool"] == "claude"


def test_a_named_tool_or_model_wins_over_the_chooser():
    seen = {"codex": quota(100.0)}
    assert starting.choose("complex", INSTALLED, seen, ORDER, "codex")["model"] == "gpt-6.2-sol"
    got = starting.choose("light", INSTALLED, seen, ORDER, "claude", "claude-opus-5-5")
    assert (got["tool"], got["model"], got["why"]) == ("claude", "claude-opus-5-5", "named in the prompt")


def test_a_probe_that_fails_still_gives_a_start(home, monkeypatch):
    monkeypatch.setattr(starting, "quotas", lambda installed: {})

    def broken(text, system):
        raise RuntimeError("agy took over 40s")

    got = starting.probe("please look at why the deploy script hangs on step three", INSTALLED, ask=broken)
    assert got["error"] == "agy took over 40s" and got["cwd"] is None and got["tier"] == "standard"
    # Nothing named and no probe: the default tool, on its own default model.
    assert got["title"].startswith("please look at why") and (got["tool"], got["model"]) == ("claude", None)
    assert got["task"] == "please look at why the deploy script hangs on step three"
    events = [json.loads(line) for line in (home / "agentop/projects/default/.project/starts.jsonl").read_text().splitlines()]
    assert events[-1]["event"] == "probe" and events[-1]["error"] == "agy took over 40s"


def test_a_task_without_files_runs_in_the_project_folder(home, monkeypatch):
    monkeypatch.setattr(starting, "quotas", lambda installed: {})
    got = starting.probe("what is the weather in Tokyo", INSTALLED, ask=lambda text, system: answer(tier="light"))
    assert got["cwd"] == str(home / "agentop/projects/default") and got["cwd_sure"]


def test_candidates_are_recent_folders_then_repositories(home):
    recent, old, repo = home / "recent", home / "old", home / "workspace" / "agentop"
    for folder in (recent, old, repo / ".git"):
        folder.mkdir(parents=True)
    (home / "workspace" / "notes").mkdir()
    now = time.time()
    registry.upsert_session("a-111111", {"project": "default", "work_dir": str(recent), "created_at": now - 60})
    registry.upsert_session("b-222222", {"project": "default", "work_dir": str(old), "created_at": now - 90 * 86400})
    assert starting.candidates(home, now) == [str(recent), str(repo)]


def row(name, last, status="running", project="default", counted=True):
    return {"id": name, "project": project, "managed": True, "counted": counted, "status": status,
            "created_at": last, "tmux": {"session": name}}


def test_tidying_closes_only_idle_default_sessions():
    now = 1_000_000.0
    rows = [row("old", 0), row("fresh", 0), row("coord", 0, project="big"), row("agent", 0, counted=False), row("boot", 0, status="starting")]
    activity = {"old": now - 25 * 3600, "fresh": now - 3600, "coord": now - 99 * 3600, "agent": now - 99 * 3600}
    assert [r["id"] for r in starting.idle_to_close(rows, activity, 24, now)] == ["old"]
    assert starting.idle_to_close(rows, activity, 0, now) == []


def test_room_is_made_from_the_session_idle_longest_if_idle_long_enough():
    now = 1_000_000.0
    rows = [row("a", 0), row("b", 0)]
    assert starting.room_to_make(rows, {"a": now - 700, "b": now - 3000}, now)["id"] == "b"
    assert starting.room_to_make(rows, {"a": now - 60, "b": now - 120}, now) is None


def test_settings_are_checked_and_kept(home):
    assert starting.settings() == {"probe_tool": "antigravity", "probe_model": None, "default_models": {}, "idle_hours": 24}
    saved = starting.save_settings({"probe_tool": "claude", "probe_model": "haiku 5.5", "tool_order": ["claude"], "idle_hours": 12}, INSTALLED)
    assert saved["probe_model"] == "claude-haiku-5-5" and "tool_order" not in saved
    assert starting.settings()["idle_hours"] == 12 and "tool_order" not in starting.settings()
    with pytest.raises(ValueError):
        starting.save_settings({"idle_hours": -1}, INSTALLED)


def test_the_probe_runs_on_an_installed_light_model(home):
    with pytest.raises(ValueError, match="not installed"):
        starting.save_settings({"probe_tool": "codex"}, ["claude"])
    with pytest.raises(ValueError, match="light model"):
        starting.save_settings({"probe_tool": "claude", "probe_model": "Opus 5.5"}, INSTALLED)
    with pytest.raises(ValueError, match="doesn't offer"):
        starting.save_settings({"probe_tool": "claude", "probe_model": "gpt-6-luna"}, INSTALLED)
    with pytest.raises(ValueError, match="Unknown tool"):
        starting.save_settings({"probe_tool": "cursor"}, INSTALLED)
    assert starting.save_settings({"probe_tool": "codex", "probe_model": None}, INSTALLED)["probe_tool"] == "codex"
    # A saved setting doesn't stop another being changed after the catalogue moves on.
    assert starting.save_settings({"idle_hours": 3}, [])["idle_hours"] == 3


def test_saves_made_at_once_keep_each_others_defaults(home, monkeypatch):
    write = starting.jsonfile.write_json_atomic

    def slow(path, data):
        time.sleep(0.05)
        write(path, data)

    monkeypatch.setattr(starting.jsonfile, "write_json_atomic", slow)
    threads = [
        threading.Thread(target=starting.save_settings, args=({"default_models": {tool: model}}, INSTALLED))
        for tool, model in (("codex", "gpt-6.2-sol"), ("claude", "sonnet 5.5"))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert starting.settings()["default_models"] == {"codex": "gpt-6.2-sol", "claude": "claude-sonnet-5-5"}


def test_default_models_are_per_tool_and_null_is_the_tools_own(home):
    saved = starting.save_settings({"default_models": {"codex": "GPT-6.2-Sol", "claude": None}}, INSTALLED)
    assert saved["default_models"] == {"codex": "gpt-6.2-sol", "claude": None}
    saved = starting.save_settings({"default_models": {"claude": "sonnet 5.5"}}, INSTALLED)
    assert saved["default_models"] == {"codex": "gpt-6.2-sol", "claude": "claude-sonnet-5-5"}
    for bad in ({"codex": "Opus 5.5"}, {"cursor": None}):
        with pytest.raises(ValueError):
            starting.save_settings({"default_models": bad}, INSTALLED)
    assert starting.settings()["default_models"]["codex"] == "gpt-6.2-sol"


def test_a_tool_left_to_the_owner_runs_their_default_model_whatever_the_tier_or_quota(home, monkeypatch):
    monkeypatch.setattr(starting, "quotas", lambda installed: {"codex": quota(99.0), "claude": quota(1.0)})
    starting.save_settings({"default_models": {"codex": "gpt-6.1-terra"}}, INSTALLED)
    for tier in ("light", "complex"):
        got = starting.probe("refactor the billing module", INSTALLED,
                             ask=lambda text, system, tier=tier: answer(tier=tier, tool="codex", tool_named=False))
        assert (got["tool"], got["model"]) == ("codex", "gpt-6.1-terra") and "chosen by the probe" in got["why"]
    got = starting.probe("summarize this", INSTALLED, ask=lambda text, system: answer(tool="claude"))
    assert (got["tool"], got["model"]) == ("claude", None) and "own default" in got["why"]


def test_a_model_the_prompt_names_wins_and_matches_loosely(home, monkeypatch):
    monkeypatch.setattr(starting, "quotas", lambda installed: {})
    starting.save_settings({"default_models": {"claude": "sonnet 5.5"}}, INSTALLED)
    got = starting.probe("with opus 5.5 fix it", INSTALLED, ask=lambda text, system: answer(tool="codex", model="opus 5.5"))
    assert (got["tool"], got["model"]) == ("claude", "claude-opus-5-5")
    got = starting.probe("with opus fix it", INSTALLED, ask=lambda text, system: answer(model="opus 5.5"))
    assert (got["tool"], got["model"], got["tool_named"]) == ("claude", "claude-opus-5-5", True)
    assert "named in the prompt" in got["why"]


def test_what_the_prompt_names_wins_over_the_probes_choice(home, monkeypatch):
    monkeypatch.setattr(starting, "quotas", lambda installed: {})
    starting.save_settings({"default_models": {"claude": "sonnet 5.5"}}, INSTALLED)

    def wrong(text, system):
        return answer(tool="claude", tool_named=False)

    got = starting.probe("use GPT-6.2-Sol to tidy the parser", INSTALLED, ask=wrong)
    assert (got["tool"], got["model"], got["tool_named"]) == ("codex", "gpt-6.2-sol", True)
    got = starting.probe("open a codex session to tidy the parser", INSTALLED, ask=wrong)
    assert (got["tool"], got["model"]) == ("codex", None)
    # The probe's own model on the tool the prompt names stays.
    got = starting.probe("ask claude to tidy the parser", INSTALLED, ask=lambda text, system: answer(tool="claude", model="Opus 5.5"))
    assert (got["tool"], got["model"]) == ("claude", "claude-opus-5-5")


def test_what_the_prompt_names_survives_a_failed_probe(home, monkeypatch):
    monkeypatch.setattr(starting, "quotas", lambda installed: {})

    def broken(text, system):
        raise RuntimeError("down")

    got = starting.probe("use codex on GPT-6.2-Sol to fix the flaky test", INSTALLED, ask=broken)
    assert (got["tool"], got["model"]) == ("codex", "gpt-6.2-sol")
    got = starting.probe("ask agy for a summary", INSTALLED, ask=broken)
    assert (got["tool"], got["model"]) == ("antigravity", None)
    # A bare alias in prose isn't taken as a model.
    got = starting.probe("write a haiku about the release", INSTALLED, ask=broken)
    assert (got["tool"], got["model"]) == ("claude", None)


def test_a_cli_mentioned_as_the_task_subject_does_not_override_the_probe(home, monkeypatch):
    monkeypatch.setattr(starting, "quotas", lambda installed: {})
    for prompt in ("debug the Claude integration", "use codex to debug the Claude integration"):
        got = starting.probe(prompt, INSTALLED, ask=lambda text, system: answer(tool="codex", tool_named=False))
        assert (got["tool"], got["model"]) == ("codex", None)


def _relist(catalogue, name, models):
    data = json.loads(catalogue.read_text())
    data["tools"][name]["models"] = models
    catalogue.write_text(json.dumps(data))


def test_the_probe_uses_a_light_model_the_tool_still_lists(home, listed):
    _relist(listed, "antigravity", [{"id": "gemini-9-high", "label": "Gemini 9 (High)", "tier": "standard"},
                                    {"id": "gemini-9-low", "label": "Gemini 9 (Low)", "tier": "light"}])
    agent, model = starting.probe_agent(INSTALLED)
    assert (agent.name, model) == ("antigravity", "gemini-9-low")
    assert starting.light_model(ClaudeAgentCli()) == "claude-haiku-5-5"


def test_a_tool_listing_no_light_model_cant_probe(home, listed):
    starting.save_settings({"probe_tool": "antigravity", "probe_model": "Gemini 3.8 Flash (Low)"}, INSTALLED)
    _relist(listed, "antigravity", [{"id": "gemini-9-high", "label": "Gemini 9 (High)", "tier": "standard"}])
    agy = agentclis.get_agent("antigravity")
    assert starting.light_model(agy) is None and not starting.can_probe(agy)
    # The saved model is gone, and agy has no light one: the probe moves to a tool that does.
    agent, model = starting.probe_agent(INSTALLED)
    assert (agent.name, model) == ("claude", "claude-haiku-5-5")
    with pytest.raises(ValueError, match="no light model"):
        starting.save_settings({"probe_tool": "antigravity", "probe_model": None}, INSTALLED)


def test_a_saved_probe_model_no_longer_light_gives_way(home, listed):
    starting.save_settings({"probe_tool": "codex", "probe_model": "gpt-6-luna"}, INSTALLED)
    _relist(listed, "codex", [{"id": "gpt-6-luna", "label": "GPT-6-Luna", "tier": "standard"},
                              {"id": "gpt-7-nano", "label": "GPT-7-Nano", "tier": "light"}])
    assert starting.probe_agent(INSTALLED)[1] == "gpt-7-nano"


def test_sessions_offer_only_listed_models(home, listed):
    _relist(listed, "codex", [{"id": "gpt-7-nova", "label": "GPT-7-Nova", "tier": "complex"}])
    codex = agentclis.get_agent("codex")
    assert starting.save_settings({"default_models": {"codex": "gpt 7 nova"}}, INSTALLED)["default_models"]["codex"] == "gpt-7-nova"
    with pytest.raises(ValueError):
        starting.save_settings({"default_models": {"codex": "gpt-6.2-sol"}}, INSTALLED)
    # The legacy roster is still what Projects validates against when a tool lists nothing.
    data = json.loads(listed.read_text())
    del data["tools"]["codex"]
    listed.write_text(json.dumps(data))
    assert codex.listed_models() == () and codex.model_id("gpt-6.2-sol") == "gpt-6.2-sol"


def test_recent_lists_launches_with_why_they_closed(home):
    starting.record({"event": "launched", "session": "fix-a1", "title": "Fix it", "tool": "codex"})
    starting.record({"event": "launched", "session": "ask-b2", "title": "Ask", "tool": "claude"})
    starting.record({"event": "closed", "session": "fix-a1", "why": "idle for 24h"})
    got = starting.recent()
    assert [r["session"] for r in got] == ["ask-b2", "fix-a1"] and got[1]["closed_why"] == "idle for 24h"


def test_codex_quota_comes_from_its_newest_rollout(tmp_path):
    day = tmp_path / ".codex/sessions/2026/11/24"
    day.mkdir(parents=True)
    future = time.time() + 3600
    limits = {"primary": {"used_percent": 40.0, "window_minutes": 300, "resets_at": future},
              "secondary": {"used_percent": 90.0, "window_minutes": 10080, "resets_at": 1}}
    lines = [{"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}},
             {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {"limit_id": "premium", "primary": None}}}]
    (day / "rollout-x.jsonl").write_text("\n".join(json.dumps(line) for line in lines))
    windows = CodexAgentCli(home=tmp_path).quota()
    assert [(w.name, w.used_percent) for w in windows] == [("5h", 40.0), ("weekly", 0.0)]
    assert ClaudeAgentCli(home=tmp_path).quota() is None


def test_agy_answers_through_its_print_flag_and_its_conversation_goes(tmp_path, monkeypatch):
    agy = AntigravityAgentCli(home=tmp_path)
    brain = tmp_path / ".gemini/antigravity-cli/brain/0f0e7a6c-1111-4222-8333-444455556666"
    brain.mkdir(parents=True)
    out = json.dumps({"conversation_id": brain.name, "status": "SUCCESS", "response": '{"ok": true}\n'})
    assert agy.ask_answer(out) == '{"ok": true}' and not brain.exists()
    assert agy.matches("agy", "agy --model m --output-format json -p=hi") is False
    assert agy.matches("agy", "agy --dangerously-skip-permissions") is True


def test_launch_starts_with_the_prompt_and_records_it(fake_agents, monkeypatch):
    from tests.test_service_live import run_service

    monkeypatch.setattr(starting, "quotas", lambda installed: {})
    with run_service() as live:
        cwd = str(Path.home())
        r = live.http.post("/start/launch", json={"prompt": "hello there", "tool": "fakeagent", "cwd": cwd, "name": "Say Hello", "title": "Say hello"})
        assert r.status_code == 202, r.text
        created = r.json()
        assert created["display_name"] == "say-hello" and created["description"] == "Say hello"
        live.wait_for(created["id"], "running")
        recent = live.http.get("/start/recent").json()
        assert recent[0]["session"] == created["id"] and recent[0]["title"] == "Say hello"
        r = live.http.post("/start/launch", json={"prompt": "", "tool": "fakeagent", "cwd": cwd, "name": "Waits", "changed": ["prompt"]})
        assert r.status_code == 202, r.text
        live.wait_for(r.json()["id"], "running")
        tools = {t["name"]: t for t in live.http.get("/start/models").json()}
        assert tools["fakeagent"]["models"] == [] and "can_probe" in tools["fakeagent"]
