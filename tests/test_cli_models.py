"""The CLI model catalogue: asking each installed tool, keeping what it said through failures, and using it."""

import asyncio
import json
import os
import stat
import sys
import threading
import time
from importlib import import_module
from types import SimpleNamespace

import pytest

from agentop import agentclis, cli_models
from agentop.agentclis.antigravity import AntigravityAgentCli
from agentop.agentclis.base import infer_tier
from agentop.agentclis.claude import ClaudeAgentCli
from agentop.agentclis.codex import CodexAgentCli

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
    agents = [ClaudeAgentCli(), CodexAgentCli(), AntigravityAgentCli()]
    monkeypatch.setattr(agentclis, "AGENTS", agents)
    return SimpleNamespace(bin=bin_dir, agents={a.name: a for a in agents}, stdin=stdin_log)


def test_each_installed_tool_is_asked_and_the_catalogue_saved(tools, private_cli_catalogue):
    data = cli_models.refresh()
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
    saved = private_cli_catalogue.read_text()
    assert "owner@example.com" not in saved and "sk-ant" not in saved
    assert stat.S_IMODE(os.stat(private_cli_catalogue).st_mode) == 0o600
    # Every tool now offers what it listed, not the builtin models.
    assert tools.agents["claude"].model_id("opus") == tools.agents["claude"].model_id("Opus 9") == "claude-opus-9"
    assert tools.agents["codex"].model_id("gpt 9 luna") == "gpt-9-luna"
    with pytest.raises(ValueError):
        tools.agents["codex"].model_id("gpt-secret")
    with pytest.raises(ValueError):
        tools.agents["claude"].model_id("claude-opus-5-5")


def test_a_failed_refresh_keeps_the_last_models_and_says_why(tools, private_cli_catalogue):
    first = cli_models.refresh()
    script(tools.bin / "codex", '[ "$1" = --version ] && exit 1\necho "auth failed: Bearer abc.def owner@example.com" >&2\nexit 2\n')
    data = cli_models.refresh()
    codex = data["tools"]["codex"]
    assert codex["status"] == "error" and codex["stale"] is True
    assert [m["id"] for m in codex["models"]] == [m["id"] for m in first["tools"]["codex"]["models"]]
    assert codex["ok_at"] == first["tools"]["codex"]["ok_at"] < codex["queried_at"]
    assert "exited with 2" in codex["error"] and "owner@example.com" not in codex["error"] and "abc.def" not in codex["error"]
    assert tools.agents["codex"].model_id("GPT-9-Sol") == "gpt-9-sol"
    assert cli_models.describe(tools.agents["codex"])["stale"] is True
    # Output it can't read is an error too, never an empty catalogue.
    script(tools.bin / "agy", '[ "$1" = models ] && echo "Please sign in"\nexit 0\n')
    agy = cli_models.refresh()["tools"]["antigravity"]
    assert agy["status"] == "error" and "listed no models" in agy["error"] and len(agy["models"]) == 3


def test_a_tool_no_longer_installed_is_marked_missing(tools):
    cli_models.refresh()
    (tools.bin / "agy").unlink()
    agy = cli_models.refresh()["tools"]["antigravity"]
    assert agy["status"] == "missing" and agy["installed"] is False and agy["models"] == []
    assert cli_models.describe(tools.agents["antigravity"])["source"] is None
    assert tools.agents["antigravity"].listed_models() == ()
    assert tools.agents["antigravity"].models == AntigravityAgentCli.builtin_models


def test_a_tool_that_hangs_is_given_up_on(tools):
    script(tools.bin / "agy", "sleep 30\n")
    started = time.monotonic()
    data = cli_models.refresh(timeout=1)
    assert time.monotonic() - started < 10
    assert data["tools"]["antigravity"]["status"] == "error" and "took over 1s" in data["tools"]["antigravity"]["error"]
    assert data["tools"]["claude"]["status"] == "ok"


def test_a_tool_found_only_by_the_users_shell_is_run_through_it(monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/zsh")
    agent = AntigravityAgentCli()
    agent.executable = "my-agy-alias"
    assert cli_models._command(agent, ["models"]) == ["/bin/zsh", "-lic", "my-agy-alias models"]
    agent.executable = "/opt/agy/bin/agy"
    assert cli_models._command(agent, ["models"]) == ["/opt/agy/bin/agy", "models"]


def test_without_a_catalogue_only_legacy_callers_see_builtin_models():
    claude = ClaudeAgentCli()
    assert claude.models == ClaudeAgentCli.builtin_models
    assert claude.listed_models() == () and cli_models.describe(claude)["source"] is None


def test_the_cache_is_per_file(tmp_path, monkeypatch):
    one, two = tmp_path / "one.json", tmp_path / "two.json"
    for target, model in ((one, "a"), (two, "b")):
        target.write_text(json.dumps({"tools": {"codex": {"status": "ok", "models": [{"id": model, "label": model, "tier": "light"}]}}}))
        os.utime(target, ns=(1, 1))
    monkeypatch.setattr(cli_models, "path", lambda: one)
    assert cli_models.models_for("codex")[0].id == "a"
    monkeypatch.setattr(cli_models, "path", lambda: two)
    assert cli_models.models_for("codex")[0].id == "b"


def test_starts_and_bootstraps_share_one_refresh_and_a_first_read_waits_for_it(monkeypatch, private_cli_catalogue):
    private_cli_catalogue.unlink()
    calls, release = [], threading.Event()

    def slow_refresh():
        calls.append(1)
        release.wait(5)
        private_cli_catalogue.write_text(json.dumps({"tools": {"codex": {"status": "ok", "models": [
            {"id": "gpt-9-sol", "label": "GPT-9-Sol", "tier": "standard"}]}}}))
        return cli_models.load()

    monkeypatch.setattr(cli_models, "refresh", slow_refresh)
    first = cli_models.refresh_in_background()
    assert cli_models.shared_refresh() is first
    threading.Timer(0.3, release.set).start()
    assert cli_models.ready(5)["tools"]["codex"]["models"][0]["id"] == "gpt-9-sol"
    assert calls == [1]
    # Once saved, a read doesn't wait, and a later bootstrap asks anew.
    assert cli_models.ready(0)["tools"]
    cli_models.wait_shared(5)
    assert calls == [1, 1]


def test_a_first_read_gives_up_waiting_after_its_bound(monkeypatch, private_cli_catalogue):
    private_cli_catalogue.unlink()
    release = threading.Event()
    monkeypatch.setattr(cli_models, "refresh", lambda: release.wait(5) or {})
    started = time.monotonic()
    assert cli_models.ready(0.2) == {} and time.monotonic() - started < 2
    release.set()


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
    monkeypatch.setattr(cli_models, "refresh", lambda timeout=25.0: calls.append(timeout) or {"tools": {}})
    for _ in range(2):
        monkeypatch.setattr(sys, "argv", ["agentop", "cli-models", "refresh", "--timeout", "5"])
        cli.main()
    assert calls == [5.0, 5.0]
    monkeypatch.setattr(sys, "argv", ["agentop", "cli-models", "list", "--json"])
    cli.main()
    assert calls == [5.0, 5.0] and json.loads(capsys.readouterr().out.split("refresh\n")[-1]) == {"version": 1, "tools": {}}


def test_the_service_start_refreshes_without_waiting(monkeypatch):
    from agentop.service import app, host, manager

    release = threading.Event()
    asked = threading.Event()

    def slow_refresh(*args, **kwargs):
        asked.set()
        release.wait(10)

    class Server:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            pass

    import uvicorn

    monkeypatch.setattr(cli_models, "refresh", slow_refresh)
    monkeypatch.setattr(host, "prepare", lambda: [ClaudeAgentCli()])
    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr(app, "create_app", lambda *a, **k: object())
    monkeypatch.setattr(manager, "serving_here", lambda exit: None)
    monkeypatch.setattr(app.signal, "signal", lambda *a: None)
    started = time.monotonic()
    app.serve(SimpleNamespace(is_loopback=True, tls=None, client_ttl_seconds=1, client_max_age_seconds=1, host="127.0.0.1",
                              port=0, tls_cert=None, tls_key=None))
    assert asked.wait(5) and time.monotonic() - started < 5
    release.set()


def test_project_relay_offers_and_accepts_the_discovered_models(tools):
    cli_models.refresh()
    relay = import_module("agentop.plugins.project-relay.relay")
    rows = {row["tool"]: row for row in relay.catalog(False)}
    assert [m["id"] for m in rows["codex"]["models"]] == ["gpt-9-astra", "gpt-9-sol", "gpt-9-luna"]
    assert rows["codex"]["discovery"]["source"] == "codex debug models"
    assert relay.pair("codex", "GPT-9-Luna") == {"tool": "codex", "model": "gpt-9-luna"}
    with pytest.raises(ValueError):
        relay.pair("codex", "gpt-6.2-sol")
    relay_cli = import_module("agentop.plugins.project-relay.cli")
    chosen = relay_cli.recommend(SimpleNamespace(tier="light"))
    assert chosen["model"] in {"claude-haiku-9", "gpt-9-luna", "gemini-9-low"}


def test_start_uses_refreshed_installations_instead_of_service_start_snapshot(private_cli_catalogue):
    from agentop.service.api.start import _available

    private_cli_catalogue.write_text(json.dumps({"tools": {
        "claude": {"installed": False, "status": "missing", "models": []},
        "codex": {"installed": True, "status": "ok", "models": []},
    }}))
    assert asyncio.run(_available(SimpleNamespace(available=["claude"]))) == ["codex"]


def test_a_cli_without_any_listed_models_cannot_probe(private_cli_catalogue):
    from agentop import starting

    private_cli_catalogue.write_text(json.dumps({"tools": {"claude": {"status": "error", "models": []}}}))
    assert not starting.can_probe(ClaudeAgentCli())
