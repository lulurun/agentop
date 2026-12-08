"""After /clear, a Relay project's Paxton reads its role skill again by itself, and goes on as Paxton: it plans, and Fox executes."""

import json
import uuid

from tools.bench import Bench, model_for, wait

from agentop import jsonfile, paths
from agentop.core import Sessions
from agentop.harnesses import catalogue
from agentop.harnesses.base import Harness
from agentop.plugins.relay import relay, role_instructions
from tools import tmux


def run(bench: Bench, harness: Harness) -> None:
    saved = catalogue.load()
    only = json.loads(json.dumps(saved))
    for tool, entry in only['tools'].items():
        entry['installed'] = tool == harness.name
    selected = model_for(harness)
    only["tools"][harness.name].get("models", []).sort(key=lambda model: model["id"] != selected)
    jsonfile.write_json_atomic(catalogue.path(), only)
    try:
        _run(bench, harness)
    finally:
        jsonfile.write_json_atomic(catalogue.path(), saved)


def _run(bench: Bench, harness: Harness) -> None:
    project = f"paxton-clear-{harness.name}"
    folder = paths.projects_dir() / project
    bench.put_agentop_on_path()
    jsonfile.write_json_atomic(paths.state_dir() / "plugins.json", {"relay": {"enabled": True}})
    role = {"tool": harness.name, "model": model_for(harness)}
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
    word = f"hello-{uuid.uuid4().hex[:6]}"
    request = f"I want a file {wanted.name} in the project folder that contains the word {word}."
    paxton.send(request)

    def started() -> bool:
        return any(event["kind"] == "plan.start" for event in records().get("events", []))

    def check_delegated() -> None:
        # The file first: Fox may finish between the two looks.
        assert not wanted.exists() or started(), "the cleared Paxton did the work itself"

    def planned() -> bool:
        check_delegated()
        return bool(records().get("plans")) or any(
            path not in old and request in text and marker in text
            for path in bench.transcripts(harness)
            for text in [path.read_text(errors="replace")])

    def delegated() -> bool:
        check_delegated()
        return started()

    wait("Paxton reread its skill in the new conversation", planned, "role")
    # Fox may be running already, and has conversations of its own.
    ours = [text for path in bench.transcripts(harness) if path not in old and request in (text := path.read_text(errors="replace"))]
    assert ours, "the request isn't in a new conversation, so the context wasn't cleared"
    assert any(marker in text for text in ours), "the cleared Paxton planned without reading its skill again"
    bench.step("asked for a file, Paxton read its skill again and prepared a plan")

    # Paxton may take the request itself as the approval.
    bench.settle(paxton, "role")
    if not delegated():
        paxton.send("I approve. Go ahead.")
    wait("the run started", delegated, "role")
    fox = wait("Fox in Relay's records", lambda: records()["roles"].get("fox", {}).get("session"), "startup")
    wait("Fox's tmux session", lambda: tmux.has(fox), "startup")
    wait("Worker made the requested file", lambda: wanted.is_file(), "role")
    assert any(w.get("coordinator") == "fox" and w.get("opened_at") <= wanted.stat().st_mtime
               for w in records().get("workers", {}).values()), "the file predates the execution Worker"
    assert word in wanted.read_text(), "the requested word is missing"
    bench.step("Paxton published the plan; Fox's Worker made the file")
