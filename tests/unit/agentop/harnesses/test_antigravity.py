import json

import pytest

from agentop import harnesses
from agentop.harnesses.antigravity import AntigravityHarness


@pytest.mark.parametrize("placeholder", [
    "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
    "Plan mode: research & plan only (shift+tab to cycle)",
    "Accept-edits mode: file edits auto-approved (shift+tab to cycle)",
])
@pytest.mark.parametrize("mark", [">", "\x1b[94m>\x1b[39m"], ids=["no-color", "color"])
def test_antigravity_mode_placeholders_are_not_a_draft_even_unstyled(mark, placeholder):
    def screen(typed):
        return (" \u2503 Auto is now the default agent mode\n \u2503 esc to dismiss\n" + "\u2500" * 80 + f"\n{mark} {typed}\n"
                + "\u2500" * 80 + "\n? for shortcuts      auto\x1b[2m \u00b7 Gemini 4 Hydrogen \u00b7 low\n")

    agent = AntigravityHarness()
    assert agent.input_problem(screen(placeholder)) is None
    assert "unsent text" in agent.input_problem(screen(f"{placeholder} and more"))
    assert "unsent text" in agent.input_problem(screen("Auto mode: please"))


def test_antigravity_stays_out_of_automatic_clearing():
    assert AntigravityHarness().prompt_mark is None


def test_without_the_variable_agy_launches_as_before(monkeypatch):
    monkeypatch.delenv("AGENTOP_GEMINI_DIR", raising=False)
    assert harnesses.get_agent("antigravity").launch_cmd == "agy --dangerously-skip-permissions"


def test_antigravity_background_task_is_busy():
    agent = harnesses.get_agent("antigravity")
    assert agent.busy("● running\n? for shortcuts   low · 1 task(s) · /tasks\n\n")
    assert agent.busy("Generating...\nesc to cancel   low")
    assert not agent.busy("I started 1 task(s) · earlier\n>\n? for shortcuts   low")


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


def test_antigravity_finds_the_conversation_in_the_log_of_its_run(tmp_path, monkeypatch):
    from datetime import datetime

    from agentop.harnesses import antigravity

    log_dir = tmp_path / ".gemini" / "antigravity-cli" / "log"
    log_dir.mkdir(parents=True)
    started = datetime(2026, 11, 15, 21, 56, 1).timestamp()
    conversation = "d27f8d20-bfdb-4cdc-b297-c4e21978d562"
    (log_dir / "cli-20261115_215601.log").write_text(
        "I1115 conversation_manager.go:1] Starting new conversation (agent=false)\n"
        f"I1115 conversation_manager.go:2] Created conversation {conversation}\n"
        "I1115 server.go:3] Full redraw completed (rerenderAll) for conversation  (epoch 0, items 1)\n"
    )
    agent = antigravity.AntigravityHarness(home=tmp_path)
    assert agent.session_id_after(1, started) == conversation
    assert agent.session_id_after(1, started + 3600) is None
