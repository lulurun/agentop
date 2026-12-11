import json
import os
import threading
import time

import pytest

from agentop import harnesses
from agentop.harnesses import catalogue
from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.claude import ClaudeHarness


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
