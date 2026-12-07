"""After /clear, a Relay project's Paxton reads its role skill again by itself, and goes on as Paxton: it plans, and Fox executes."""

import json
import uuid

from agentop import jsonfile, paths
from agentop.core import Sessions
from agentop.harnesses.base import Harness
from agentop.plugins.relay import relay, role_instructions
from tools import tmux
from tools.bench import Bench, model_for, wait


def run(bench: Bench, harness: Harness) -> None:
    project = f"paxton-clear-{harness.name}"
    folder = paths.projects_dir() / project
    bench.isolation.trust(folder)
    bench.put_agentop_on_path()
    jsonfile.write_json_atomic(paths.state_dir() / "plugins.json", {"relay": {"enabled": True}})
    # Claude Haiku 5.5 ignored the role rules after a clear, and nobody runs Paxton on a light model.
    role = {"tool": harness.name, "model": model_for(harness, "standard")}
    paxton = Sessions.get(relay.create_project(project, {"paxton": role, "fox": role})["paxton_session"])
    bench.sessions.append(paxton)

    def records() -> dict:
        return json.loads((folder / ".project" / "relay.json").read_text())

    bench.settle(paxton, "role")
    before = records()
    assert not before.get("draft") and not before.get("plans"), "Paxton made a plan before it was asked for anything"
    bench.step(f"Relay started Paxton as {paxton.id}")

    old = set(bench.transcripts(harness))
    paxton.clear()
    bench.settle(paxton, "control")
    # Added after the clear, and only to this file: AGENTS.md, which the CLI loads by itself, has the skill's text too.
    marker = f"SKILL-{uuid.uuid4().hex[:6]}"
    with (folder / role_instructions.FILES["paxton"]).open("a") as skill:
        skill.write(f"\n<!-- {marker} -->\n")
    bench.step("core cleared Paxton's context")

    # Names no role, skill or plan. An agent that has lost its role just writes the file.
    wanted = folder / "greeting.txt"
    request = f"I want a file {wanted.name} in the project folder that contains the word hello-{uuid.uuid4().hex[:6]}."
    paxton.send(request)

    def started() -> bool:
        return any(event["kind"] == "run.start" for event in records().get("events", []))

    def check_delegated() -> None:
        # The file first: Fox may finish between the two looks.
        assert not wanted.exists() or started(), "the cleared Paxton did the work itself"

    def planned() -> bool:
        check_delegated()
        return bool(records().get("draft") or records().get("plans"))

    def delegated() -> bool:
        check_delegated()
        return started()

    wait("a plan in Relay's records", planned, "role")
    # Fox may be running already, and has conversations of its own.
    ours = [text for path in bench.transcripts(harness) if path not in old and request in (text := path.read_text(errors="replace"))]
    assert ours, "the request isn't in a new conversation, so the context wasn't cleared"
    assert any(marker in text for text in ours), "the cleared Paxton planned without reading its skill again"
    bench.step("asked for a file, Paxton read its skill again and saved a plan")

    # Paxton may take the request itself as the approval.
    bench.settle(paxton, "role")
    if not delegated():
        paxton.send("I approve. Go ahead.")
    wait("the run started", delegated, "role")
    fox = wait("Fox in Relay's records", lambda: records()["roles"].get("fox", {}).get("session"), "startup")
    wait("Fox's tmux session", lambda: tmux.has(fox), "startup")
    bench.step("Paxton published the plan and started Fox on it")
