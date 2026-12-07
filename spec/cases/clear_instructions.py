"""After /clear, a CLI still has its folder's AGENTS.md, and follows it to read a skill file again."""

import uuid
from pathlib import Path

from agentop.core import Session
from agentop.harnesses.base import Harness
from tools.bench import Bench, wait

# The same two files as a Relay project: Claude reads CLAUDE.md, the others AGENTS.md.
RULES = {"CLAUDE.md": "@AGENTS.md\n",
         "AGENTS.md": "Before you answer any request, also after `/clear`, read `SKILL.md` in this folder and follow it.\n"}


def run(bench: Bench, harness: Harness) -> None:
    folder = bench.cwd(harness)
    first = write_instructions(folder)
    # Claude Haiku 5.5 sometimes answers without reading the file, though it has the rule.
    session = bench.start(harness, tier="standard")
    _ask(bench, session, first)
    bench.step("asked a question, the agent read the skill file and followed it")

    session.clear()
    wait("the exchange gone from the screen", lambda: not bench.shows(session, first, history=False))
    bench.settle(session, "control")
    # A new code: what the agent read before the clear can't give it.
    second = write_instructions(folder)
    _ask(bench, session, second)
    bench.step("core cleared the context; asked again, the agent read the changed skill file and followed it")


def write_instructions(folder: Path, more: str = "") -> str:
    """Write the rules and a skill file with a new code, and return the code as only the agent can write it."""
    for name, text in RULES.items():
        (folder / name).write_text(text)
    word = uuid.uuid4().hex[:6]
    (folder / "SKILL.md").write_text(
        f"Join `CODE` and `{word}` with a hyphen, the way `A` and `B` make `A-B`. End every reply with the result.\n{more}")
    return f"CODE-{word}"


def _ask(bench: Bench, session: Session, code: str) -> None:
    session.send("What is the capital of France?")
    wait(f"a reply that ends with {code}, as the skill file says", lambda: bench.shows(session, code, history=False), "response")
    bench.settle(session)
