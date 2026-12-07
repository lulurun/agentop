"""The hook the core gives a CLI at launch runs, and records the turn's events in the session's events file."""

import json
import time

from agentop.core.status.hooks import event_path
from agentop.harnesses.base import Harness
from tools.bench import Bench, Skip, riddle, wait

# Antigravity is started without a hook.
HOOKED = ("claude", "codex")
TURN = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]


def run(bench: Bench, harness: Harness) -> None:
    if harness.name not in HOOKED:
        raise Skip(f"the core gives {harness.name} no hook")
    session = bench.start(harness)
    events_file = event_path(session.id)

    def records():
        return [json.loads(line) for line in events_file.read_text().splitlines()]

    # The command notes when it ran, to compare with the events on either side of it.
    _, printed = riddle()
    ran = bench.cwd(harness) / "ran"
    (bench.cwd(harness) / "probe.sh").write_text(f"date +%s >> {ran}\necho {printed}\n")
    sent = time.time()
    session.send("Use your shell tool to run this command exactly once, then reply with only what it printed: sh probe.sh")
    wait("a Stop record in the events file", lambda: any(r["event"] == "Stop" for r in records()), "response")
    found = records()
    (bench.folder / "events.jsonl").write_text(events_file.read_text())

    assert [r["event"] for r in found] == TURN, f"expected {TURN}, got {[r['event'] for r in found]}"
    assert {r["tool"] for r in found} == {harness.name}, f"records name another tool: {found}"
    assert len({r.get("conversation") for r in found}) == 1 and found[0].get("conversation"), f"no one conversation: {found}"
    at = {r["event"]: r["at"] for r in found}
    times = ran.read_text().split()
    assert len(times) == 1, f"the command ran {len(times)} times"
    # `date` gives whole seconds.
    assert sent <= at["UserPromptSubmit"] <= at["PreToolUse"] < int(times[0]) + 1 and int(times[0]) <= at["PostToolUse"] <= at["Stop"], \
        f"events out of step with the command, which ran at {times[0]}: {at}"
    assert bench.shows(session, printed), "the agent didn't reply with what the command printed"
    bench.step(f"the events file has {', '.join(TURN)}, around the command's own time")
