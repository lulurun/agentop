"""An agent hands off, saves the reply in a file, has its context cleared, and goes on from its instructions and that file.

The loop of Relay's Fox, without Relay: the spec does what Relay's service does between two of Fox's turns.
"""

import json

from agentop.core.status.hooks import event_path
from agentop.harnesses.base import Harness
from cases import handoff_matrix
from cases.clear_instructions import write_instructions
from tools.bench import Bench, wait

DUTIES = """
When another session sends you a result, write that result into `progress.txt` in this folder.
When you are asked to continue, read `progress.txt` and reply with what it says.
"""


def run(bench: Bench, source: Harness, target: Harness) -> None:
    folder = bench.cwd(source)
    progress = folder / "progress.txt"
    first = write_instructions(folder, DUTIES)
    session, result = handoff_matrix.reply(bench, source, target, "standard")

    def events() -> list[dict]:
        return [json.loads(line) for line in event_path(session.id).read_text().splitlines()]

    wait(f"the result in {progress.name}", lambda: progress.exists() and result in progress.read_text(), "response")
    # An agent can't clear itself: the CLIs take /clear only between turns. So, like Relay, wait for the turn that saved the file to end.
    wait("the end of that turn", lambda: any(e["event"] == "Stop" and e["at"] > progress.stat().st_mtime for e in events()), "response")
    bench.settle(session)
    saved, before = progress.stat().st_mtime, events()
    assert bench.shows(session, result, history=False), "the result left the screen by itself, so clearing would prove nothing"
    bench.step(f"{source.name} wrote the result into {progress.name}, and its turn ended")

    session.clear()
    wait("the exchange gone from the screen",
         lambda: not any(bench.shows(session, text, history=False) for text in (first, result)))
    bench.settle(session, "control")
    # A new code: what the agent read before the clear can't give it.
    second = write_instructions(folder, DUTIES)
    bench.step("core cleared the context")

    # Names neither file. /clear starts no turn, so Relay sends Fox such a prompt too.
    session.send("Continue from the recorded progress.")
    wait(f"a reply with {result} from {progress.name} and {second} from the changed skill file",
         lambda: bench.shows(session, result, second, history=False), "response")
    bench.settle(session)

    (bench.folder / "events.jsonl").write_text(event_path(session.id).read_text())
    after = events()[len(before):]
    old, new = before[-1]["conversation"], {e["conversation"] for e in after if e["event"] in ("UserPromptSubmit", "Stop")}
    assert len(new) == 1 and old not in new, f"the context wasn't cleared: conversation {old} went on as {new}"
    # With the waits above, this puts the save before the clear.
    assert progress.stat().st_mtime == saved, f"{progress.name} was written again after the clear"
    bench.step(f"told to continue, {source.name} read its changed skill file and {progress.name}, in a new conversation")
