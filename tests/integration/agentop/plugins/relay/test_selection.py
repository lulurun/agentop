"""Automatic tool selection: measured quota or a fair observed history, through the real gathering and choosing."""

import json
import sys
import time
from collections import Counter

import pytest

from agentop import harnesses
from agentop.harnesses import claude as claude_harness
from agentop.harnesses import quota_probe
from agentop.harnesses.base import Model
from agentop.plugins.relay import confine, engine, quota
from tests.support.relay import local, pilot, relay_command

__all__ = ["local"]
# The real process runner, taken before the suite's guard replaces it for each test.
START = quota_probe._start


def account(raw):
    return quota_probe.account_id(raw)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """The real Codex and Claude harnesses against a private sign-in, with scripted quota surfaces."""
    codex_home, claude_home = tmp_path / "codex", tmp_path / "claude"
    for folder in (codex_home, claude_home):
        folder.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": "secret-token", "account_id": "acct-1"}}))
    (claude_home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "secret-oauth"}}))

    def admit(project, tool):
        if tool == "antigravity":
            raise confine.LaunchDenied(tool, "no verified protected launch path")
        return {"tool": tool}

    monkeypatch.setattr(confine, "admit", admit)
    for name, models in {"codex": [("codex-standard", "standard"), ("codex-complex", "complex")],
                         "claude": [("claude-standard", "standard")], "antigravity": [("agy-standard", "standard")]}.items():
        agent = harnesses.get_agent(name)
        monkeypatch.setattr(agent, "_models", tuple(Model(i, i, t) for i, t in models))
        monkeypatch.setattr(agent, "executable", f"/fake/{name}")

    class Host:
        codex_live = None  # The rateLimits/read result, or None when app-server can't be reached.
        claude_text = None
        ran = []

        def rpc(self, cmd, methods):
            self.ran.append(cmd[0])
            if self.codex_live is None:
                raise quota_probe.Unavailable("did not run")
            return [{"result": {"account": {"type": "chatgpt"}}}, self.codex_live]

        def json_output(self, cmd, drop_env=()):
            self.ran.append(cmd[0])
            if self.claude_text is None:
                raise quota_probe.Unavailable("did not run")
            if cmd[1] == "auth":
                return {"loggedIn": True, "orgId": "org-1", "email": "owner@example.com"}
            return {"local_command": "usage", "num_turns": 0, "result": self.claude_text}

        def codex(self, used, *, resets=3600, account="acct-1"):
            self.codex_live = {"result": {"accountId": account, "rateLimits": {
                "limitId": "codex", "primary": {"usedPercent": used, "windowDurationMins": 300,
                                                "resetsAt": int(time.time() + resets)}}}}

        def claude(self, used):
            self.claude_text = f"Current session: {used}% used\nCurrent week (all models): 1% used"

        def rollout(self, used, *, resets=3600, account="acct-1", age=10):
            day = codex_home / "sessions/2026/01/01"
            day.mkdir(parents=True, exist_ok=True)
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
            rows = [{"type": "session_meta", "payload": {"creator_account_id": account}},
                    {"timestamp": at, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
                        "primary": {"used_percent": used, "window_minutes": 300, "resets_at": time.time() + resets}}}}]
            (day / "rollout-a.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n")

    found = Host()
    found.ran = []
    monkeypatch.setattr(quota_probe, "rpc", found.rpc)
    monkeypatch.setattr(quota_probe, "json_output", found.json_output)
    return found


def select(data=None, tier="standard", tool=None, model=None):
    data = {} if data is None else data
    return engine.choose(data, tool, model, tier, quota.gather(None, tool))


def hired(data, selection):
    """Record the choice as a Worker attempt does."""
    workers = data.setdefault("workers", {})
    workers[f"W{len(workers) + 1}"] = {"tool": selection["tool"], "opened_at": time.time(), "rounds": []}


def test_auto_selection_uses_fresh_quota_or_fair_observed_history(host):
    # Fresh known quota: the clearly less used tool, with its evidence in the reason and the record.
    host.codex(80)
    host.claude(10)
    got = select()
    assert got["tool"] == "claude" and "codex at 80% (codex app-server" in got["why"]
    assert "claude at 10% (claude -p /usage)" in got["why"] and "clearly less measured use" in got["why"]
    seen = got["basis"]["providers"]
    assert seen["codex"]["account"] == account("acct-1") and seen["claude"]["account"] == account("org-1")
    assert seen["codex"]["windows"][0]["resets_at"] and seen["codex"]["observed_at"]
    # A provider Workers can't run on is excluded, with the launch gate's reason.
    assert seen["antigravity"]["state"] == "unavailable" and "protected launch" in got["why"]
    assert "secret" not in json.dumps(got) and "owner@example.com" not in json.dumps(got)

    # A window which reset since it was observed says nothing: not 0% used.
    host.codex_live = host.claude_text = None
    host.rollout(70, resets=-5)
    codex = select()["basis"]["providers"]["codex"]
    assert codex["state"] == "unknown" and "reset after the observation" in codex["reason"]
    assert codex["used_percent"] is None
    host.rollout(70, age=3600)
    assert "stale: observed" in select()["basis"]["providers"]["codex"]["reason"]
    # Another account's record is not this sign-in's quota.
    host.rollout(5, account="acct-2")
    assert "another account" in select()["basis"]["providers"]["codex"]["reason"]
    host.rollout(5, account=None)
    assert "records no account" in select()["basis"]["providers"]["codex"]["reason"]
    host.rollout(5)
    assert select()["basis"]["providers"]["codex"]["state"] == "known"


def test_absent_auth_gated_and_unsigned_surfaces_are_unknown_or_excluded(host, tmp_path, monkeypatch):
    got = select()
    seen = got["basis"]["providers"]
    assert seen["codex"]["state"] == seen["claude"]["state"] == "unknown"
    assert "no rollout" not in seen["claude"]["reason"] and "did not run" in seen["claude"]["reason"]
    assert "app-server did not run" in seen["codex"]["reason"]
    assert "%" not in got["why"]

    host.codex_live = {"error": {"code": -32000, "message": "authentication required for owner@example.com"}}
    codex = select()["basis"]["providers"]["codex"]
    assert codex["state"] == "unknown" and "authentication required for <email>" in codex["reason"]

    (tmp_path / "claude/.credentials.json").unlink()
    got = select()
    assert got["tool"] == "codex" and got["basis"]["providers"]["claude"]["state"] == "unavailable"
    assert "No usable claude sign-in" in got["why"]

    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-not-recorded")
    claude = select()["basis"]["providers"]["claude"]
    assert claude["state"] == "unknown" and "API key" in claude["reason"]
    assert "key-not-recorded" not in json.dumps(claude)

    from agentop.harnesses import catalogue

    everything = catalogue.path().read_text()
    catalogue.path().write_text(json.dumps({"version": 1, "tools": {
        "codex": {"tool": "codex", "installed": True, "status": "ok", "models": []}}}))
    got = select()
    assert got["basis"]["providers"]["claude"] == {"state": "unavailable", "reason": "not installed"}
    catalogue.path().write_text(everything)

    (tmp_path / "codex/auth.json").unlink()
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(confine.LaunchDenied):
        select()


def test_overrides_are_deterministic_and_run_no_quota_command(host):
    host.codex(99)
    data = {}
    for _ in range(3):
        got = select(data, tool="codex", model="codex-standard")
        assert (got["tool"], got["model"], got["why"]) == ("codex", "codex-standard", "named in the prompt")
        hired(data, got)
    got = select(data, tier="complex", tool="codex")
    assert (got["tool"], got["model"]) == ("codex", "codex-complex")
    assert got["basis"]["mode"] == "explicit" and not host.ran


def test_repeated_unknown_choices_rotate_and_follow_outcomes(host):
    data, chosen = {}, []
    for _ in range(8):
        got = select(data)
        chosen.append(got["tool"])
        hired(data, got)
    assert Counter(chosen) == {"codex": 4, "claude": 4}
    assert chosen[:4] == ["codex", "claude", "codex", "claude"]
    assert got["basis"]["providers"]["codex"]["history"]["admissions"] == 4
    assert got["basis"]["history_seconds"] == 24 * 3600

    # A recent failed launch holds its provider back until something succeeds or the hour passes.
    failed = {"events": [{"kind": "worker.launch-denied", "tool": "codex", "at": time.time()}]}
    got = select(failed)
    assert got["tool"] == "claude" and "no recent failed launch" in got["why"]
    failed["events"][0]["at"] -= 7200
    assert select(failed)["tool"] == "codex"

    # Metered usage breaks an admissions tie only when every candidate's samples are measured.
    def row(tool, tokens):
        return {"id": tool, "tool": tool, "account_scope": "a", "thread": tool, "request": tool, "turn": None,
                "source": "rollout", "at": time.time(), "aliases": [], "tokens": {"noncached": tokens}}

    used = {"usage_v1": {"rows": {"a": row("codex", 5000), "b": row("claude", 40)}}}
    got = select(used)
    assert got["tool"] == "claude" and "least observed usage" in got["why"]
    used["usage_v1"]["rows"]["b"]["tokens"]["noncached"] = None
    got = select(used)
    assert got["tool"] == "codex" and got["basis"]["providers"]["claude"]["history"]["usage_unknown"] == 1
    # Token counts never become a percentage.
    assert "%" not in got["why"]


def test_tier_falls_back_on_measured_exhaustion(host):
    host.codex(99)
    host.claude(20)
    got = select(tier="complex")
    assert (got["tool"], got["model"], got["basis"]["chosen_tier"]) == ("claude", "claude-standard", "standard")
    assert "no complex model with room (codex exhausted), so the standard tier" in got["why"]
    assert got["basis"]["providers"]["codex"]["state"] == "exhausted"
    # With no room anywhere, the least used is taken and the reason says it is exhausted.
    host.claude(95)
    got = select(tier="standard")
    assert got["tool"] == "claude" and "every available provider is measured exhausted" in got["why"]


def test_model_scoped_limits_apply_only_to_their_models(host):
    host.claude_text = ("Current session: 5% used\nCurrent week (all models): 5% used\n"
                        "Current week (Opus): 100% used")
    host.codex(50)
    assert select()["basis"]["providers"]["claude"]["state"] == "known"
    agent = harnesses.get_agent("claude")
    agent._models = (Model("claude-opus-9", "Opus 9", "standard"),)
    assert select()["basis"]["providers"]["claude"]["state"] == "exhausted"


def test_a_provider_which_refuses_use_is_exhausted_at_any_percentage(host):
    host.codex(0)
    host.codex_live["result"]["ordinaryUsageAllowed"] = False
    host.claude(50)
    got = select()
    assert got["tool"] == "claude" and got["basis"]["providers"]["codex"]["state"] == "exhausted"
    host.claude(95)
    assert select()["tool"] == "codex"  # Both refused or full: the lowest measured use.


def test_the_quota_runners_are_bounded_and_read_real_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_probe, "_start", START)
    server = tmp_path / "server.py"
    server.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' in m:\n"
        "        print('noise', flush=True)\n"
        "        print(json.dumps({'id': m['id'], 'result': m['method']}), flush=True)\n")
    replies = quota_probe.rpc([sys.executable, str(server)], ["account/read", "account/rateLimits/read"])
    assert [r["result"] for r in replies] == ["account/read", "account/rateLimits/read"]
    assert quota_probe.json_output([sys.executable, "-c", "print('{\"a\": 1}')"]) == {"a": 1}
    monkeypatch.setattr(quota_probe, "TIMEOUT", 0.5)
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    started = time.monotonic()
    for run in (lambda: quota_probe.output(sleeper), lambda: quota_probe.rpc(sleeper, [])):
        with pytest.raises(quota_probe.Unavailable, match="took over"):
            run()
    assert time.monotonic() - started < 10
    for command in (["/no/such/tool"], [sys.executable, "-c", "raise SystemExit(3)"]):
        with pytest.raises(quota_probe.Unavailable):
            quota_probe.output(command)


def test_antigravity_quota_is_the_providers_own_fraction(monkeypatch):
    agent = harnesses.get_agent("antigravity")
    monkeypatch.setattr(agent, "executable", "/fake/agy")
    bucket = {"window": "weekly", "remaining_fraction": 0.25, "reset_time": "2030-01-01T00:00:00Z"}
    groups = [{"name": "Gemini Models", "description": "Models within this group: Gemini 4 Hydrogen",
               "buckets": [bucket, {"window": "5h"}]}]
    monkeypatch.setattr(quota_probe, "json_output", lambda cmd: {"command": {"data": {"groups": groups}}})
    reading = agent.quota_reading()
    window, = reading.windows
    assert (window.used_percent, window.models, reading.account) == (75.0, ("Gemini 4 Hydrogen",), None)
    monkeypatch.setattr(quota_probe, "json_output", lambda cmd: {})
    assert "reports no limit" in agent.quota_reading().reason


def test_claude_usage_reset_times_are_read(host):
    now = time.mktime((2026, 12, 14, 10, 0, 0, 0, 0, 0))
    text = ("Current session: 75% used · 3h 1m of 5h · resets Dec 14, 1:40pm (Asia/Tokyo)\n"
            "Current week (all models): 57% used · day 4 of 7 · resets Jan 2, 7pm (Asia/Tokyo)\n"
            "Current week (Sonnet only): 3% used")
    session, week, sonnet = claude_harness._usage_windows(text, now)
    assert (session.name, session.used_percent, week.name, sonnet.models) == ("5h", 75.0, "weekly", ("Sonnet",))
    assert time.gmtime(session.resets_at)[:5] == (2026, 12, 14, 4, 40)
    assert time.gmtime(week.resets_at)[:5] == (2027, 1, 2, 10, 0)
    assert sonnet.resets_at is None


def test_hire_records_the_basis_and_status_shows_it(local):
    p = pilot(local)
    local.here.session = p.fox
    result = relay_command(local, "fox", "execute", "M1A1", "--brief", "Verify it")
    data = engine.load("pilot")
    worker = data["workers"][result["worker"]]
    assert worker["tool"] != "codex", worker["selection"]
    assert worker["selection_basis"]["mode"] == "auto"
    observed = {e["tool"]: e for e in data["events"] if e["kind"] == "provider.quota-observed"}
    assert observed["codex"]["state"] == "exhausted" and observed["codex"]["used_percent"] == 95
    assert observed[worker["tool"]]["state"] == "known" and observed["codex"]["worker"] == result["worker"]
    shown = relay_command(local, "status", result["worker"])
    assert shown["record"]["selection_basis"]["providers"]["codex"]["state"] == "exhausted"

    named = relay_command(local, "fox", "execute", "M1A2", "--brief", "Verify it", "--tool", "codex")
    assert engine.load("pilot")["workers"][named["worker"]]["selection_basis"]["mode"] == "explicit"


def test_schema_2_records_without_the_new_fields_still_load_and_select(local):
    p = pilot(local)
    local.here.session = p.fox
    first = relay_command(local, "fox", "execute", "M1A1", "--brief", "Verify it", "--tool", "codex")
    data = engine.load("pilot")
    worker = data["workers"][first["worker"]]
    worker.pop("selection_basis", None)
    data["events"] = [e for e in data["events"] if e["kind"] != "provider.quota-observed"]
    engine.save("pilot", data)
    assert engine.load("pilot")["schema_version"] == 2
    second = relay_command(local, "fox", "execute", "M1A2", "--brief", "Verify it")
    assert engine.load("pilot")["workers"][second["worker"]]["selection_basis"]["mode"] == "auto"
    assert "selection_basis" not in relay_command(local, "status", first["worker"])["record"]
