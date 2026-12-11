import pytest

from agentop.core.tmux import PasteError
from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.base import Harness, infer_tier
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness

RULE = "\x1b[38;5;244m" + "─" * 40 + "\x1b[39m"


def screens(mark, placeholder, tail):
    return {
        "idle": f"{RULE}\n{mark} {placeholder}\n{RULE}\n{tail}\n",
        "draft": f"{RULE}\n{mark} half typed\x1b[7m \x1b[0m\n{RULE}\n{tail}\n",
        "second line": f"{RULE}\n{mark} \n  more\n{RULE}\n{tail}\n",
    }


@pytest.mark.parametrize(("agent", "shown", "busy"), [
    (ClaudeHarness(), screens("❯", '\x1b[7mT\x1b[0;2mry "fix lint errors"\x1b[0m', "bypass permissions on"),
     "· esc to interrupt"),
    (CodexHarness(), screens("\x1b[1m›\x1b[0m", "\x1b[2mAsk Codex to do anything\x1b[0m", "gpt-6 default · /tmp/w"),
     "esc to interrupt"),
    (AntigravityHarness(), screens("\x1b[94m>\x1b[39m", "\x1b[90mAuto mode: edits\x1b[39m", "? for shortcuts"),
     "esc to cancel"),
])
def test_each_adapter_tells_an_idle_input_from_an_unsafe_one(agent, shown, busy):
    assert agent.clear_command == "/clear"
    assert agent.input_problem(shown["idle"]) is None
    assert "unsent text" in agent.input_problem(shown["draft"])
    assert "unsent text" in agent.input_problem(shown["second line"])
    assert "busy" in agent.input_problem(shown["idle"] + busy)
    assert "isn't on screen" in agent.input_problem("$ \n")


def test_a_tool_without_a_clear_command_is_refused():
    with pytest.raises(PasteError, match="no clear command"):
        Harness().clear_context("none", 1, lambda: True)


def test_cli_config_variables_move_each_tools_state(monkeypatch, tmp_path):
    for variable, folder in (("CLAUDE_CONFIG_DIR", "c"), ("CODEX_HOME", "x"), ("AGENTOP_GEMINI_DIR", "g g")):
        monkeypatch.setenv(variable, str(tmp_path / folder))
    assert ClaudeHarness().transcripts_root() == tmp_path / "c" / "projects"
    assert CodexHarness().dir == tmp_path / "x"
    assert AntigravityHarness().transcripts_root() == tmp_path / "g g" / "antigravity-cli" / "brain"
    assert f"--gemini_dir='{tmp_path / 'g g'}'" in AntigravityHarness().launch_cmd
    # A home given outright, as tests and the archive do, wins.
    assert ClaudeHarness(tmp_path / "h").transcripts_root() == tmp_path / "h" / ".claude" / "projects"
    assert "--gemini_dir" not in AntigravityHarness(tmp_path / "h").launch_cmd


def test_tiers_come_from_the_tools_own_words():
    assert infer_tier("Gemini 4 (Low)") == "light" and infer_tier("Gemini 4 (XHigh)") == "complex"
    assert infer_tier("Opus 9", "For complex work and everyday tasks") == "complex"
    assert infer_tier("Haiku 9", "Fastest for quick answers") == "light"
    assert infer_tier("GPT-5.6-Luna", "Legacy fast model for simpler tasks.") == "light"
    assert infer_tier("GPT-6.2-Sol", "Fast, go-to model for coding and everyday work.") == "standard"
    assert infer_tier("Sonnet 5.5", "Most efficient for simpler tasks") == "standard"
    assert infer_tier("Gemini 9 Pro") == "standard"


def test_each_tool_starts_with_its_catalogue_models():
    from agentop.harnesses.antigravity import AntigravityHarness
    from agentop.harnesses.base import TIERS
    from agentop.harnesses.claude import ClaudeHarness
    from agentop.harnesses.codex import CodexHarness

    claude = ClaudeHarness()
    assert claude.model_id("Sonnet 5.5") == claude.model_id("sonnet 5.5") == "claude-sonnet-5-5"
    assert claude.model_id("claude-opus-5-5") == "claude-opus-5-5"
    assert claude._build_cmd(claude.launch_cmd, {"model": "claude-opus-5-5"}).endswith(" --model claude-opus-5-5")
    with pytest.raises(ValueError, match='"Opus 5.5"'):
        claude.model_id("gpt-6.2-sol")
    for agent in (claude, CodexHarness(), AntigravityHarness()):
        assert sorted({m.tier for m in agent.models}) == sorted(TIERS)
    assert CodexHarness().model_id("GPT-6.2-Sol") == "gpt-6.2-sol"
