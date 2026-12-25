"""What each tool's screens say. The files are real captures (tests/support/agent_screens); text written out here is synthetic."""

import re
from pathlib import Path

import pytest

from agentop import harnesses
from agentop.core.status.health import safe_text, shown_text

SCREENS = Path(__file__).parents[3] / "support/agent_screens"
RULE = "─" * 60


def real(name):
    return (SCREENS / f"{name}.ansi").read_text()


def read(tool, screen):
    return harnesses.get_agent(tool).read_screen(screen)


def shown(reading):
    return {k for k in ("dialog", "limit", "working", "background") if getattr(reading, k)}


REAL_DIALOGS = [
    ("claude-trust-200x50", "trust"), ("claude-trust-44x40", "trust"), ("claude327-trust-100x30", "trust"),
    ("claude-imports-200x50", "imports"), ("claude-imports-44x40", "imports"), ("claude327-imports-100x30", "imports"),
    ("claude-startup-200x50", "startup"), ("claude327-startup-100x30", "startup"),
    ("claude-permission-100x40", "permission"), ("claude-permission-44x40", "permission"),
    ("claude-permission_file-100x40", "permission"), ("claude-permission_file-44x40", "permission"),
    ("claude327-permission-100x40", "permission"),
    ("claude-plan-100x40", "plan"), ("claude-plan-44x40", "plan"), ("claude327-plan-100x40", "plan"),
    ("claude-question-100x40", "question"),
    ("codex-permission-100x40", "permission"), ("codex-permission-44x40", "permission"),
    ("codex-trust-100x40", "trust"), ("codex-sign_in-100x40", "sign_in"), ("antigravity-sign_in-100x40", "sign_in"),
]


@pytest.mark.parametrize("name,kind", REAL_DIALOGS)
def test_real_dialogs(name, kind):
    reading = read(re.match("[a-z]+", name)[0], real(name))
    assert (reading.dialog, shown(reading)) == (kind, {"dialog"})
    text = shown_text(reading, None)
    assert text.startswith("open dialog, ") and safe_text("screen", text) == text


@pytest.mark.parametrize("name,limit,resets", [
    ("claude-limit-100x40", "banner", "11:26am (UTC)"), ("claude-limit-44x40", "banner", "11:27am (UTC)"),
    ("claude327-limit-100x40", "banner", "11:29am (UTC)"), ("claude-limit_dismissed-100x40", "entry", "11:26am (UTC)"),
    ("codex-limit-100x40", "entry", "11:30 AM"), ("codex-limit-44x40", "entry", "11:31 AM")])
def test_real_limits(name, limit, resets):
    reading = read(re.match("[a-z]+", name)[0], real(name))
    assert (reading.limit, reading.resets, shown(reading)) == (limit, resets, {"limit"})


@pytest.mark.parametrize("name,timer", [
    ("claude-working-100x40", True), ("claude-working-44x40", True), ("claude327-working-100x40", False),
    ("codex-working-100x40", True), ("codex-working_command-100x40", True)])
def test_real_turns_under_way(name, timer):
    reading = read(re.match("[a-z]+", name)[0], real(name))
    assert (reading.working, reading.timer, reading.dialog, reading.limit) == (True, timer, None, None)


@pytest.mark.parametrize("name", ["claude-subagent-100x40", "claude-background-100x40", "codex-background-100x40"])
def test_real_work_outside_a_turn(name):
    assert shown(read(name.split("-")[0], real(name))) == {"background"}


@pytest.mark.parametrize("name", [
    "claude-decoy-100x40",  # an answer that quotes a trust question, a limit and an approval
    "codex-decoy-100x40",
    "claude-api_429-100x40",  # a refused API request, not a usage limit
    "codex-idle-100x40"])
def test_real_idle_screens_and_quotes_show_nothing_to_attend_to(name):
    reading = read(name.split("-")[0], real(name))
    assert reading.input and not shown(reading)


def test_a_dialog_left_above_a_shell_prompt_is_over():
    assert not shown(read("claude", real("claude-exited_after_trust-100x40")))


def test_colours_change_nothing():
    for file in SCREENS.glob("*.ansi"):
        tool = re.match("[a-z]+", file.name)[0]
        coloured = file.read_text()
        assert read(tool, coloured) == read(tool, re.sub(r"\x1b\[[0-9;:]*m", "", coloured)), file.name


def claude_box(above, foot="  ⏵⏵ bypass permissions on (shift+tab to cycle)"):
    return f"❯ go\n\n{above}\n\n{RULE}\n❯ \n{RULE}\n{foot}\n"


def test_synthetic_claude_trust_of_a_repository():
    reading = read("claude", f"{RULE}\n Trust this repository?\n\n /work/proj\n\n ❯ Yes, I trust this repository\n   No, exit\n\n"
                             " Enter to confirm · Esc to cancel\n")
    assert reading.dialog == "trust"


def test_synthetic_unknown_dialog_is_still_a_dialog():
    reading = read("claude", f"{RULE}\n Share feedback?\n\n ❯ Later\n   Now\n\n enter to confirm · esc to cancel\n")
    assert reading.dialog == "other"


@pytest.mark.parametrize("text,resets", [
    ("You've hit your weekly limit · resets Dec 3, 7pm (Asia/Tokyo) · out of usage credits", "Dec 3, 7pm (Asia/Tokyo)"),
    ("You've hit your 5-hour limit · resets 1:40pm (Asia/Tokyo) · out of usage credits", "1:40pm (Asia/Tokyo)"),
    ("You've hit your weekly limit", None)])
def test_synthetic_claude_limit_wordings(text, resets):
    reading = read("claude", claude_box(f"  ⎿  {text}"))
    assert (reading.limit, reading.resets) == ("entry", resets)


@pytest.mark.parametrize("above", [
    "● You've hit your weekly limit · resets 7pm (Asia/Tokyo)",  # the agent says it
    "  ⎿  You've hit your weekly limit · resets 7pm (Asia/Tokyo)\n\n❯ go on\n\n● Done.",  # over, and followed by an answer
    "● Bash(cat notes)\n  ⎿  notes: You've hit your weekly limit"])
def test_synthetic_claude_limit_words_elsewhere(above):
    assert not shown(read("claude", claude_box(above)))


def test_synthetic_claude_sign_in_has_run_out():
    assert read("claude", claude_box("  ⎿  Login reached its time limit · Please run /login")).dialog == "sign_in"
    assert not read("claude", claude_box("● Login reached its time limit · Please run /login")).dialog


def codex_box(above):
    return f"› go\n\n{above}\n\n{RULE}\n› Ask Codex to do anything\n{RULE}\n  gpt-6-codex default · /work/proj · X\n"


def test_synthetic_codex_screens():
    assert read("codex", "• The plan is ready.\n\n  Implement this plan?\n\n› 1. Yes, implement this plan\n  2. No, stay in Plan mode\n\n"
                         "  Press enter to confirm or esc to go back\n").dialog == "plan"
    dated = read("codex", codex_box("■ You've hit your usage limit. Try again at Dec 31st, 2026 7:05 PM."))
    assert (dated.limit, dated.resets) == ("entry", "Dec 31st, 2026 7:05 PM")
    expired = "■ Your access token could not be refreshed. Please log out and sign in again."
    assert read("codex", codex_box(expired)).dialog == "sign_in"
    assert not shown(read("codex", codex_box("■ You've hit your usage limit. Try again at 7:05 PM.\n\n› again\n\n• Done.")))


def agy(above, below="? for shortcuts", width=60):
    rule = "─" * width
    return f"> go\n\n{above}\n\n{rule}\n>\n{rule}\n{below}\n"


# The layout of a quota stop recorded from Antigravity 1.6.2, with every value made up.
AGY_LIMIT = ("⚠ You've reached your Example quota limit. Resets Dec 31 at 8:21 AM.\n  Upgrade your plan:\n"
             "  https://example.invalid/upgrade\n  Error ID: 0")
AGY_PANEL = ("Antigravity CLI  quota limit reached\nQuota limit reached  (Example)\n\n> Upgrade your plan\n  Not now\n"
             "  Wait until quota resets Dec 31 at 8:21 AM\n\nKeyboard: ↑/↓ Navigate  enter Select  esc Close\n"
             + " " * 25 + "auto · Example Model · high")


@pytest.mark.parametrize("below,limit", [(AGY_PANEL, "banner"), ("? for shortcuts", "entry")])
def test_synthetic_antigravity_limit(below, limit):
    reading = read("antigravity", agy(AGY_LIMIT, below))
    assert (reading.limit, reading.resets, reading.dialog) == (limit, "Dec 31 at 8:21 AM", None)


@pytest.mark.parametrize("title,options,kind", [
    ("Do you trust the contents of this project?", ("Yes, I trust this folder", "No, exit"), "trust"),
    ("Run this command?", ("Yes, allow once", "No, deny access"), "permission"),
    ("Allow access to this file?", ("Yes, allow once", "No, deny access"), "permission"),
    ("Allow calling this tool?", ("Yes, allow once", "No, deny access"), "permission")])
def test_synthetic_antigravity_dialogs(title, options, kind):
    dialog = f"{title}\n\n> {options[0]}\n  {options[1]}\n\n↑/↓ Navigate · enter Select"
    assert read("antigravity", dialog).dialog == kind
    assert read("antigravity", agy("● Working on it", dialog)).dialog == kind
    # The same words in an answer, with the input line below them.
    assert not shown(read("antigravity", agy("● It asks:\n" + "\n".join(f"  {line}" for line in dialog.splitlines()))))


def test_synthetic_antigravity_sign_in_has_run_out():
    assert read("antigravity", agy("⚠ Authentication expired. Please log back in.")).dialog == "sign_in"


@pytest.mark.parametrize("tool", ["claude", "codex", "antigravity"])
@pytest.mark.parametrize("screen", ["", "\n\n", "$ ", "❯", "›", ">", RULE, f"{RULE}\n❯", f"{RULE}\n{RULE}", "Press enter to continue"])
def test_scraps_say_nothing(tool, screen):
    assert not shown(read(tool, screen))
