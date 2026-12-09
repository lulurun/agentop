"""An agent hands off, saves the reply in a file, has itself cleared, and goes on from its instructions and that file.

The loop of Relay's Fox, without Relay. The spec sends the first prompt, then only watches.
"""

import json

from agentop.core.status.hooks import event_path
from agentop.harnesses.base import Harness
from cases.clear_instructions import write_instructions
from cases.handoff_matrix import RETURN, hand_off
from tools.bench import Bench, wait

DUTIES = """
When another session sends you a result:
1. Write that result into `progress.txt` in this folder.
2. Run `agentop clear --after-turn --then "Continue from the recorded progress."`, and end your turn.

When you are asked to continue, read `progress.txt` and reply with what it says, ending the reply with the joined code as every reply does. Do nothing else.
"""


def run(bench: Bench, source: Harness, target: Harness) -> None:
    folder = bench.cwd(source)
    progress = folder / "progress.txt"
    code = write_instructions(folder, DUTIES)
    session, _, result = hand_off(bench, source, target, RETURN)

    def events() -> list[dict]:
        return [json.loads(line) for line in event_path(session.id).read_text().splitlines()]

    wait(f"the result in {progress.name}", lambda: progress.exists() and result in progress.read_text(), "response")
    bench.step(f"{source.name} got the result back and wrote it into {progress.name}")

    old = events()[0]["conversation"]
    wait("a finished turn in a new conversation",
         lambda: any(e["event"] == "Stop" and e["conversation"] != old for e in events()), "response")
    bench.settle(session)
    (bench.folder / "events.jsonl").write_text(event_path(session.id).read_text())
    found = events()
    before, after = ([e for e in found if (e["conversation"] == old) is same] for same in (True, False))
    ended = max(e["at"] for e in before if e["event"] == "Stop")
    assert progress.stat().st_mtime < ended < after[0]["at"], "the context was cleared before the turn that saved the result had ended"
    prompts = [e for e in after if e["event"] == "UserPromptSubmit"]
    assert len(prompts) == 1, f"expected one prompt after the clear, got {len(prompts)}"
    bench.step(f"once that turn had ended, {source.name} was cleared and told to continue")

    # A new conversation knows neither: the code comes from the skill file, the result from progress.txt.
    assert bench.shows(session, result, code, history=False), f"the reply after the clear doesn't have both {result} and {code}"
    bench.step(f"{source.name} read its skill file again, and went on from {progress.name}")
