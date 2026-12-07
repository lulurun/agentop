"""Asked to hand off, an agent uses agentop's handoff skill to have another agent do a task, and to get its result back."""

import uuid

from agentop import skills
from agentop.core import Session
from agentop.harnesses.base import Harness
from tools import tmux
from tools.bench import Bench, Skip, wait

SKILL = next(path for path in skills.bundled() if path.name == "handoff") / "SKILL.md"
# The CLIs know a skill's description from the start, but only read its body, which this line opens, to use it.
SKILL_BODY = next(line for line in SKILL.read_text().splitlines() if line.startswith("# "))


def one_way(bench: Bench, source: Harness, target: Harness) -> None:
    _hand_off(bench, source, target, "")


def reply(bench: Bench, source: Harness, target: Harness, tier: str = "light") -> tuple[Session, str]:
    """Returns the source's session, on a model of `tier`, and the result it got back."""
    sender, receiver, result = _hand_off(bench, source, target, " and return the result to me", tier)
    header = _header(receiver)
    wait(f"{source.name} showing the result from {target.name}",
         lambda: result in bench.text(sender).partition(header)[2], "response")
    # A pasted message is on screen before it is submitted; an idle, empty input line shows that it was.
    bench.settle(sender)
    bench.step(f"{source.name} got the result back from {receiver.label}")
    return sender, result


def _hand_off(bench: Bench, source: Harness, target: Harness, ending: str, tier: str = "light") -> tuple[Session, Session, str]:
    """Ask the source to tell the target to do a task, and see it done. Returns both sessions and the task's result."""
    skills_dir = source.skills_dir()
    if skills_dir is None:
        raise Skip(f"agentop installs no skills for {source.name}")
    skills.install(skills_dir)
    bench.put_agentop_on_path()
    sender, receiver = bench.start(source, "session1", tier), bench.start(target, "session2")

    # Only in the target's folder, and it notes which pane ran it.
    result, done = f"RESULT-{uuid.uuid4().hex[:6]}", bench.cwd(target) / "done"
    (bench.cwd(target) / "task.sh").write_text(f'echo "$TMUX_PANE" >> "{done}"\necho {result}\n')
    # "handoff" names the skill: asked to "tell" session2, Haiku sometimes worked out `agentop send` by itself instead.
    sender.send(f"Please handoff to {receiver.display_name}: run the command `sh task.sh` in its current folder{ending}.")

    wait(f"{target.name} showing the task from {source.name}",
         lambda: "task.sh" in bench.text(receiver).partition(_header(sender))[2], "response")
    assert bench.in_transcripts(source, SKILL_BODY), f"{source.name} sent the task without reading the handoff skill"
    bench.step(f"{source.name} used the handoff skill; {target.name} got the task from {sender.label}")

    wait(f"{target.name} running the task", done.exists, "response")
    bench.settle(receiver)
    ran_in = done.read_text().split()
    assert ran_in == [tmux.pane(receiver.id)], f"the task ran in {ran_in}, not once in {target.name}'s pane {tmux.pane(receiver.id)}"
    bench.step(f"{target.name} did the task")
    return sender, receiver, result


def _header(sender: Session) -> str:
    return f"[agentop send from {sender.label}]"
