"""The CLI model catalogue: asking each installed tool, keeping what it said through failures, and using it."""

import json
import os
import stat
import sys
import threading
import time
from importlib import import_module
from types import SimpleNamespace

import pytest

from agentop import harnesses
from agentop.harnesses import catalogue
from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.base import infer_tier
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness

CLAUDE_MODELS = [
    {"value": "default", "resolvedModel": "claude-opus-9", "displayName": "Default (recommended)", "description": "Opus 9"},
    {"value": "opus", "resolvedModel": "claude-opus-9", "displayName": "Opus 9", "description": "For complex work"},
    {"value": "haiku", "resolvedModel": "claude-haiku-9", "displayName": "Haiku 9", "description": "Fastest for quick answers"},
    {"value": "claude-sonnet-8", "resolvedModel": "claude-sonnet-8", "displayName": "Sonnet 8", "description": "Efficient for routine tasks"},
]
CODEX_MODELS = [
    {"slug": "gpt-9-sol", "display_name": "GPT-9-Sol", "description": "Go-to model for coding.", "visibility": "list", "priority": 2},
    {"slug": "gpt-9-astra", "display_name": "GPT-9-Astra", "description": "Our most capable model for complex coding.", "visibility": "list", "priority": 1},
    {"slug": "gpt-9-luna", "display_name": "GPT-9-Luna", "description": "Fast and affordable model for easier tasks.", "visibility": "list", "priority": 3},
    {"slug": "gpt-secret", "display_name": "Hidden", "description": "", "visibility": "hide", "priority": 0},
]


def script(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """claude, codex and agy as scripts that answer only their listing commands, and fail on anything that would be a prompt."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "agentop"))
    response = {"type": "control_response", "response": {"subtype": "success", "request_id": "agentop-models", "response": {
        "models": CLAUDE_MODELS, "account": {"email": "owner@example.com", "token": "sk-ant-abcdefghijklmnopqrstu"}}}}
    stdin_log = tmp_path / "claude-stdin"
    script(bin_dir / "claude", f"""[ "$1" = --version ] && {{ echo "9.9.9 (Claude Code)"; exit 0; }}
cat > {stdin_log}
grep -q '"user"' {stdin_log} && exit 3
grep -q '"initialize"' {stdin_log} || exit 4
echo 'a hook said hello'
echo '{json.dumps(response)}'
""")
    script(bin_dir / "codex", f"""[ "$1" = --version ] && {{ echo "codex-cli 9.0"; exit 0; }}
[ "$1 $2" = "debug models" ] || exit 5
echo '{json.dumps({"models": CODEX_MODELS})}'
""")
    script(bin_dir / "agy", """[ "$1" = --version ] && { echo 2.0.0; exit 0; }
[ "$1" = models ] || exit 6
echo "Fetching available models..." >&2
printf 'gemini-9-low\\tGemini 9 (Low)\\ngemini-9-high\\tGemini 9 (High)\\ngemini-9-xhigh\\tGemini 9 (XHigh)\\n'
""")
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text('model = "gpt-9-sol"\n[projects."/x"]\ntrust_level = "trusted"\n')
    agents = [ClaudeHarness(), CodexHarness(), AntigravityHarness()]
    monkeypatch.setattr(harnesses, "AGENTS", agents)
    return SimpleNamespace(bin=bin_dir, agents={a.name: a for a in agents}, stdin=stdin_log)


def test_each_installed_tool_is_asked_and_the_catalogue_saved(tools, private_harness_catalogue):
    data = catalogue.refresh()
    claude, codex, agy = (data["tools"][n] for n in ("claude", "codex", "antigravity"))
    assert [claude["status"], codex["status"], agy["status"]] == ["ok"] * 3
    assert claude["source"] == "claude initialize control request" and claude["version"] == "9.9.9 (Claude Code)"
    assert claude["default_model"] == "claude-opus-9"
    assert [(m["id"], m["tier"], m["aliases"]) for m in claude["models"]] == [
        ("claude-opus-9", "complex", ["opus"]), ("claude-haiku-9", "light", ["haiku"]), ("claude-sonnet-8", "standard", [])]
    assert [m["id"] for m in codex["models"]] == ["gpt-9-astra", "gpt-9-sol", "gpt-9-luna"]
    assert [m["tier"] for m in codex["models"]] == ["complex", "standard", "light"]
    assert codex["default_model"] == "gpt-9-sol" and codex["source"] == "codex debug models"
    assert [(m["id"], m["tier"]) for m in agy["models"]] == [("gemini-9-low", "light"), ("gemini-9-high", "standard"), ("gemini-9-xhigh", "complex")]
    # Only the initialize request went in, and nothing of the account came out.
    assert "initialize" in tools.stdin.read_text()
    saved = private_harness_catalogue.read_text()
    assert "owner@example.com" not in saved and "sk-ant" not in saved
    assert stat.S_IMODE(os.stat(private_harness_catalogue).st_mode) == 0o600
    # Every tool now offers what it listed, not the builtin models.
    assert tools.agents["claude"].model_id("opus") == tools.agents["claude"].model_id("Opus 9") == "claude-opus-9"
    assert tools.agents["codex"].model_id("gpt 9 luna") == "gpt-9-luna"
    with pytest.raises(ValueError):
        tools.agents["codex"].model_id("gpt-secret")
    with pytest.raises(ValueError):
        tools.agents["claude"].model_id("claude-opus-5-5")


def test_a_failed_refresh_keeps_the_last_models_and_says_why(tools, private_harness_catalogue):
    first = catalogue.refresh()
    script(tools.bin / "codex", '[ "$1" = --version ] && exit 1\necho "auth failed: Bearer abc.def owner@example.com" >&2\nexit 2\n')
    data = catalogue.refresh()
    codex = data["tools"]["codex"]
    assert codex["status"] == "error" and codex["stale"] is True
    assert [m["id"] for m in codex["models"]] == [m["id"] for m in first["tools"]["codex"]["models"]]
    assert codex["ok_at"] == first["tools"]["codex"]["ok_at"] < codex["queried_at"]
    assert "exited with 2" in codex["error"] and "owner@example.com" not in codex["error"] and "abc.def" not in codex["error"]
    assert tools.agents["codex"].model_id("GPT-9-Sol") == "gpt-9-sol"
    assert catalogue.describe(tools.agents["codex"])["stale"] is True
    # Output it can't read is an error too, never an empty catalogue.
    script(tools.bin / "agy", '[ "$1" = models ] && echo "Please sign in"\nexit 0\n')
    agy = catalogue.refresh()["tools"]["antigravity"]
    assert agy["status"] == "error" and "listed no models" in agy["error"] and len(agy["models"]) == 3


def test_a_tool_no_longer_installed_is_marked_missing(tools):
    catalogue.refresh()
    (tools.bin / "agy").unlink()
    agy = catalogue.refresh()["tools"]["antigravity"]
    assert agy["status"] == "missing" and agy["installed"] is False and agy["models"] == []
    assert catalogue.describe(tools.agents["antigravity"])["source"] is None
    assert tools.agents["antigravity"].listed_models() == ()
    assert tools.agents["antigravity"].models == AntigravityHarness.builtin_models


def test_a_tool_that_hangs_is_given_up_on(tools):
    script(tools.bin / "agy", "sleep 30\n")
    started = time.monotonic()
    data = catalogue.refresh(timeout=1)
    assert time.monotonic() - started < 10
    assert data["tools"]["antigravity"]["status"] == "error" and "took over 1s" in data["tools"]["antigravity"]["error"]
    assert data["tools"]["claude"]["status"] == "ok"


def test_a_tool_found_only_by_the_users_shell_is_run_through_it(monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/zsh")
    agent = AntigravityHarness()
    agent.executable = "my-agy-alias"
    assert catalogue._command(agent, ["models"]) == ["/bin/zsh", "-lic", "my-agy-alias models"]
    agent.executable = "/opt/agy/bin/agy"
    assert catalogue._command(agent, ["models"]) == ["/opt/agy/bin/agy", "models"]


def test_without_a_catalogue_only_legacy_callers_see_builtin_models():
    claude = ClaudeHarness()
    assert claude.models == ClaudeHarness.builtin_models
    assert claude.listed_models() == () and catalogue.describe(claude)["source"] is None


def test_the_cache_is_per_file(tmp_path, monkeypatch):
    one, two = tmp_path / "one.json", tmp_path / "two.json"
    for target, model in ((one, "a"), (two, "b")):
        target.write_text(json.dumps({"tools": {"codex": {"status": "ok", "models": [{"id": model, "label": model, "tier": "light"}]}}}))
        os.utime(target, ns=(1, 1))
    monkeypatch.setattr(catalogue, "path", lambda: one)
    assert catalogue.models_for("codex")[0].id == "a"
    monkeypatch.setattr(catalogue, "path", lambda: two)
    assert catalogue.models_for("codex")[0].id == "b"


def test_tiers_come_from_the_tools_own_words():
    assert infer_tier("Gemini 4 (Low)") == "light" and infer_tier("Gemini 4 (XHigh)") == "complex"
    assert infer_tier("Opus 9", "For complex work and everyday tasks") == "complex"
    assert infer_tier("Haiku 9", "Fastest for quick answers") == "light"
    assert infer_tier("GPT-5.6-Luna", "Legacy fast model for simpler tasks.") == "light"
    assert infer_tier("GPT-6.2-Sol", "Fast, go-to model for coding and everyday work.") == "standard"
    assert infer_tier("Sonnet 5.5", "Most efficient for simpler tasks") == "standard"
    assert infer_tier("Gemini 9 Pro") == "standard"


def test_every_refresh_command_asks_again(monkeypatch, capsys):
    from agentop import cli

    calls = []
    monkeypatch.setattr(catalogue, "refresh", lambda timeout=25.0: calls.append(timeout) or {"tools": {}})
    for _ in range(2):
        monkeypatch.setattr(sys, "argv", ["agentop", "harness-catalogue", "refresh", "--timeout", "5"])
        cli.main()
    assert calls == [5.0, 5.0]
    monkeypatch.setattr(sys, "argv", ["agentop", "harness-catalogue", "list", "--json"])
    cli.main()
    assert calls == [5.0, 5.0] and json.loads(capsys.readouterr().out.split("refresh\n")[-1]) == catalogue.load()


def serve_once(monkeypatch, refresh):
    """Run api.serve up to its listening, with refresh standing in for the catalogue's; what it did, in order."""
    from agentop import api
    from agentop.service.v3 import service_control

    done = []

    class Server:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            done.append("listen")

    import uvicorn

    monkeypatch.setattr(catalogue, "refresh", lambda *a, **k: done.append("refresh") or refresh())
    monkeypatch.setattr(harnesses, "prepare", lambda: done.append("prepare") or [ClaudeHarness()])
    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr(api, "create_app", lambda *a, **k: object())
    monkeypatch.setattr(service_control, "serving_here", lambda exit: None)
    monkeypatch.setattr(api.signal, "signal", lambda *a: None)
    api.serve(SimpleNamespace(is_loopback=True, tls=None, client_ttl_seconds=1, client_max_age_seconds=1, host="127.0.0.1",
                              port=0, tls_cert=None, tls_key=None))
    return done


def test_a_first_start_makes_the_catalogue_before_it_listens(monkeypatch, private_harness_catalogue):
    saved = private_harness_catalogue.read_text()
    private_harness_catalogue.unlink()
    assert serve_once(monkeypatch, lambda: private_harness_catalogue.write_text(saved)) == ["refresh", "prepare", "listen"]


def test_a_start_with_a_catalogue_asks_no_tool(monkeypatch):
    assert serve_once(monkeypatch, lambda: pytest.fail("the saved catalogue is enough")) == ["prepare", "listen"]


def test_relay_offers_and_accepts_the_discovered_models(tools):
    catalogue.refresh()
    relay = import_module("agentop.plugins.relay.relay")
    rows = {row["tool"]: row for row in relay.catalog(False)}
    assert [m["id"] for m in rows["codex"]["models"]] == ["gpt-9-astra", "gpt-9-sol", "gpt-9-luna"]
    assert rows["codex"]["discovery"]["source"] == "codex debug models"
    assert relay.pair("codex", "GPT-9-Luna") == {"tool": "codex", "model": "gpt-9-luna"}
    with pytest.raises(ValueError):
        relay.pair("codex", "gpt-6.2-sol")
    relay_cli = import_module("agentop.plugins.relay.cli")
    chosen = relay_cli.recommend(SimpleNamespace(tier="light"))
    assert chosen["model"] in {"claude-haiku-9", "gpt-9-luna", "gemini-9-low"}


def _relist(listed, name, models):
    data = json.loads(listed.read_text())
    data["tools"][name]["models"] = models
    listed.write_text(json.dumps(data))


def test_default_models_are_per_tool_and_null_is_the_tools_own(listed):
    assert catalogue.default_models() == {}
    assert catalogue.save_default_models({"codex": "GPT-6.2-Sol", "claude": None}) == {"codex": "gpt-6.2-sol", "claude": None}
    assert catalogue.save_default_models({"claude": "sonnet 5.5"}) == {"codex": "gpt-6.2-sol", "claude": "claude-sonnet-5-5"}
    for bad in ({"codex": "Opus 5.5"}, {"cursor": None}, ["codex"]):
        with pytest.raises(ValueError):
            catalogue.save_default_models(bad)
    assert catalogue.default_models()["codex"] == "gpt-6.2-sol"


def test_saving_default_models_keeps_the_other_settings(listed):
    catalogue.settings_path().parent.mkdir(parents=True, exist_ok=True)
    catalogue.settings_path().write_text(json.dumps({"idle_hours": 12, "probe_tool": "claude"}))
    catalogue.save_default_models({"codex": "gpt-6.2-sol"})
    assert catalogue.settings() == {"idle_hours": 12, "probe_tool": "claude", "default_models": {"codex": "gpt-6.2-sol"}}


def test_saves_made_at_once_keep_each_others_defaults(listed, monkeypatch):
    write = catalogue.jsonfile.write_json_atomic

    def slow(path, data):
        time.sleep(0.05)
        write(path, data)

    monkeypatch.setattr(catalogue.jsonfile, "write_json_atomic", slow)
    threads = [threading.Thread(target=catalogue.save_default_models, args=({tool: model},))
               for tool, model in (("codex", "gpt-6.2-sol"), ("claude", "sonnet 5.5"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert catalogue.default_models() == {"codex": "gpt-6.2-sol", "claude": "claude-sonnet-5-5"}


def test_default_models_are_only_listed_ones(listed):
    _relist(listed, "codex", [{"id": "gpt-7-nova", "label": "GPT-7-Nova", "tier": "complex"}])
    codex = harnesses.get_agent("codex")
    assert catalogue.save_default_models({"codex": "gpt 7 nova"})["codex"] == "gpt-7-nova"
    with pytest.raises(ValueError):
        catalogue.save_default_models({"codex": "gpt-6.2-sol"})
    # The legacy roster is still what Projects validates against when a tool lists nothing.
    data = json.loads(listed.read_text())
    del data["tools"]["codex"]
    listed.write_text(json.dumps(data))
    assert codex.listed_models() == () and codex.model_id("gpt-6.2-sol") == "gpt-6.2-sol"


def test_codex_quota_comes_from_its_newest_rollout(tmp_path):
    day = tmp_path / ".codex/sessions/2026/11/24"
    day.mkdir(parents=True)
    future = time.time() + 3600
    limits = {"primary": {"used_percent": 40.0, "window_minutes": 300, "resets_at": future},
              "secondary": {"used_percent": 90.0, "window_minutes": 10080, "resets_at": 1}}
    lines = [{"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}},
             {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {"limit_id": "premium", "primary": None}}}]
    (day / "rollout-x.jsonl").write_text("\n".join(json.dumps(line) for line in lines))
    windows = CodexHarness(home=tmp_path).quota()
    assert [(w.name, w.used_percent) for w in windows] == [("5h", 40.0), ("weekly", 0.0)]
    assert ClaudeHarness(home=tmp_path).quota() is None


def test_agy_answers_through_its_print_flag_and_its_conversation_goes(tmp_path):
    agy = AntigravityHarness(home=tmp_path)
    brain = tmp_path / ".gemini/antigravity-cli/brain/0f0e7a6c-1111-4222-8333-444455556666"
    brain.mkdir(parents=True)
    out = json.dumps({"conversation_id": brain.name, "status": "SUCCESS", "response": '{"ok": true}\n'})
    assert agy.ask_answer(out) == '{"ok": true}' and not brain.exists()
    assert agy.matches("agy", "agy --model m --output-format json -p=hi") is False
    assert agy.matches("agy", "agy --dangerously-skip-permissions") is True


def listed_with(monkeypatch, home=None):
    asked = []

    def run(args, stdin):
        asked.append(args)
        return "gemini-x\tGemini X\n"

    if home:
        monkeypatch.setenv("AGENTOP_GEMINI_DIR", str(home))
    else:
        monkeypatch.delenv("AGENTOP_GEMINI_DIR", raising=False)
    harnesses.get_agent("antigravity").list_models(run)
    return asked


def test_antigravity_lists_models_from_the_moved_folder(monkeypatch, tmp_path):
    home = tmp_path / "with space"
    assert listed_with(monkeypatch, home) == [[f"--gemini_dir={home}", "models"]]
    assert listed_with(monkeypatch) == [["models"]]
