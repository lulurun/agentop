"""A Relay project's pursuit record: Worker tasks, Fox's stop reasons, and the event log review reads.

Kept in `<project>/.project/` (tasks.json, events.jsonl) and mirrored into the track (track.py).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from agentop import projects
from agentop.jsonfile import write_json_atomic

from . import track
from .track import TrackError as PursuitError

MAX_ROUNDS = 3
# An owner decision review shares reviews/ with pursuit reviews but never counts as one.
REFLECTION_PLACEHOLDER = "(Fox writes this.)"
KINDS = ("done", "waiting", "owner", "blocked")
NEXT_FILE = "NEXT.md"
# A --next made of these alone says nothing a cleared context can act on.
NEXT_PLACEHOLDERS = {
    "", "tbd", "todo", "next", "na", "n a", "none", "nothing", "same", "same as before", "wait", "waiting",
    "continue", "carry on", "see above", "as above", "the next action", "next action", "done",
}


def _meta(project: str) -> Path:
    return projects.meta_dir(project)


@contextmanager
def _locked(project: str):
    _meta(project).mkdir(parents=True, exist_ok=True)
    with open(_meta(project) / "pursuit.lock", "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


def _tasks_path(project: str) -> Path:
    return _meta(project) / "tasks.json"


def _events_path(project: str) -> Path:
    return _meta(project) / "events.jsonl"


def load_tasks(project: str, *, strict: bool = False) -> list[dict]:
    try:
        data = json.loads(_tasks_path(project).read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        if strict:
            raise OSError(f"Cannot read {project} task records: {exc}") from exc
        return []
    if strict and (not isinstance(data, dict) or not isinstance(data.get("tasks"), list)):
        raise OSError(f"Invalid {project} task records")
    return data.get("tasks", []) if isinstance(data, dict) else []


def _save_tasks(project: str, tasks: list[dict]) -> None:
    write_json_atomic(_tasks_path(project), {"tasks": tasks})


def log(project: str, kind: str, **fields) -> dict:
    event = {"at": time.time(), "kind": kind, **fields}
    _meta(project).mkdir(parents=True, exist_ok=True)
    _append_event(_events_path(project), event, durable="relay_event" in fields)
    return event


def _append_event(path: Path, event: dict, *, durable: bool) -> None:
    with open(path, "a") as f:
        # A retry starts on its own line even if the previous process died mid-record.
        f.write(("\n" if durable else "") + json.dumps(event, ensure_ascii=False) + "\n")
        if durable:
            f.flush()
            os.fsync(f.fileno())


def events(project: str, since: float = 0.0) -> list[dict]:
    try:
        lines = _events_path(project).read_text().splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("at", 0) >= since:
            found.append(event)
    return found


def next_path(project: str) -> Path:
    n = track.generation(project)
    return track.gen_dir(project, n) / NEXT_FILE if n else _meta(project) / NEXT_FILE


def check_next(text: str) -> str:
    """The --next text, stripped. Raises PursuitError for an empty or placeholder one."""
    text = (text or "").strip()
    words = re.sub(r"[\W_]+", " ", text).strip().lower()
    if words in NEXT_PLACEHOLDERS or (text.startswith("<") and text.endswith(">")) or len(words) < 8:
        raise PursuitError(
            "--next must say what you will do next and why, in a sentence: it is all a cleared context starts from"
        )
    return text


def write_next(project: str, kind: str, text: str) -> Path:
    """NEXT.md, replaced whole so a reader never sees half of it."""
    path = next_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = f"# Next\nDate: {time.strftime('%Y-%m-%d %H:%M')} · yield {kind}\n\n{text.strip()}\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def resolve_artifact(project: str, path: str) -> Path:
    """The artifact's absolute path, which must be inside the project folder. Raises PursuitError."""
    root = projects.folder(project).resolve()
    target = (root / Path(path).expanduser()).resolve()
    if target != root and root not in target.parents:
        raise PursuitError(f"The artifact must be inside the project folder {root}: {path}")
    if target == root or projects.META_DIR in target.relative_to(root).parts:
        raise PursuitError(f"The artifact must be a file in the project folder, not {path}")
    return target


_ANY_PREFIX = re.compile(r"^P\d+_M\d+A\d+(?:-\d+)?_")
MAX_ARTIFACT_TRIES = 100


def result_prefix(direction: int, action: str) -> str:
    """The prefix of a task's result files, P{N}_M{m}A{a}_: one action of one direction, whatever the attempt."""
    return f"P{direction}_{action}_"


def name_artifact(project: str, path: str, prefix: str, attempt: int, tasks: list[dict]) -> str:
    """The artifact's path for a new task, relative to the project folder, its name starting with `prefix`.

    A name with another action's or direction's prefix is refused; one already on disk or named by an
    earlier task gets `-{attempt}` (and a count) before its suffix, so a retry never overwrites it. Raises PursuitError.
    """
    root = projects.folder(project).resolve()
    target = resolve_artifact(project, path)
    name = target.name
    if not name.startswith(prefix):
        other = _ANY_PREFIX.match(name)
        if other:
            raise PursuitError(
                f"The artifact {path} starts with {other[0]}, which is not this task's prefix {prefix}. "
                f"Name it {prefix}{name[len(other[0]):]} (or leave the prefix out and agentop adds it)"
            )
        name = prefix + name
    claimed = set()
    for task in tasks:
        try:
            claimed.add(resolve_artifact(project, task["artifact"]))
        except (PursuitError, KeyError, TypeError, OSError):
            continue
    stem, suffix = (name[: -len(Path(name).suffix)], Path(name).suffix) if Path(name).suffix else (name, "")
    candidates = [name] + [f"{stem}-{attempt}{suffix}"] + [f"{stem}-{attempt}-{i}{suffix}" for i in range(2, MAX_ARTIFACT_TRIES)]
    for candidate in candidates:
        chosen = target.with_name(candidate)
        if chosen not in claimed and not os.path.lexists(chosen):
            return chosen.relative_to(root).as_posix()
    raise PursuitError(f"Every name like {name} is taken; pick another --artifact")


def open_tasks(project: str) -> list[dict]:
    return [t for t in load_tasks(project) if t["status"] == "open"]




def awaiting_report(task: dict) -> bool:
    return task["status"] == "open" and task["rounds"][-1].get("reported_at") is None


def _update(project: str, task_id: str, change, event: str, relay_event: str) -> dict:
    with _locked(project):
        tasks = load_tasks(project, strict=True)
        task = next((t for t in tasks if t["status"] == "open" and t["id"] == task_id), None)
        if task is None:
            raise PursuitError(f"{task_id} is not an open task. agentop relay task list shows them")
        change(task)
        task["relay_event"] = {"id": relay_event, "kind": event}
        _save_tasks(project, tasks)
        return task


def open_task(project: str, session: str, tool: str, cwd: str, goal: str, accept: list[str], artifact: str,
              action: str | None = None, model: str | None = None, brief: str = "", *,
              dispatch: dict | None = None, relay_event: str) -> dict:
    """Record a new task before its session starts; with a track, its ID comes from the counter. Raises PursuitError."""
    goal = goal.strip()
    accept = [a.strip() for a in accept if a.strip()]
    if not goal:
        raise PursuitError("A task needs --goal: the one outcome it delivers")
    if not accept:
        raise PursuitError("A task needs at least one --accept: a criterion you will check its result against")
    resolve_artifact(project, artifact)
    if action is not None and not track.exists(project):
        raise PursuitError("--action needs a published plan")
    with _locked(project):
        if not projects.exists(project):
            raise PursuitError(f"No project called {project}")
        tasks = load_tasks(project, strict=True)
        if any(t["status"] == "open" and t["session"].lower() == session.lower() for t in tasks):
            raise PursuitError(f"{session} already has an open task. Accept, reject, or fail it first")
        if action is not None:
            action = track.check_action(project, action)
        requested = artifact
        if action is not None:
            counter = track.load_counter(project)
            attempt = counter["tasks"].get(f"P{counter['direction']}_{action}", 0) + 1
            artifact = name_artifact(project, artifact, result_prefix(counter["direction"], action), attempt, tasks)
        if track.exists(project):
            task_id, direction = track.next_task_id(project, action)
        else:
            task_id, direction = f"t{len(tasks) + 1}", None
        task = {
            "id": task_id,
            "action": action,
            "direction": direction,
            "model": model,
            "brief": (brief or "").strip()[:500],
            "session": session,
            "tool": tool,
            "cwd": cwd,
            "goal": goal,
            "accept": accept,
            "artifact": artifact,
            **({"artifact_requested": requested} if requested != artifact else {}),
            **({"dispatch": dispatch} if dispatch is not None else {}),
            "status": "open",
            "opened_at": time.time(),
            "rounds": [{"sent_at": time.time()}],
            "relay_event": {"id": relay_event, "kind": "open"},
        }
        tasks.append(task)
        _save_tasks(project, tasks)
    return task


def report(project: str, task_id: str, summary: str, blocked: bool = False, *, relay_event: str,
           artifact_sha256: str | None = None) -> dict:
    """The session's result for the current round. Without `blocked`, its artifact must exist. Raises PursuitError."""
    if not summary.strip():
        raise PursuitError("A report needs a summary: what you did, and the evidence it works")

    def change(task):
        current = task["rounds"][-1]
        if current.get("reported_at") is not None:
            raise PursuitError(f"Round {len(task['rounds'])} of {task['id']} is reported already; wait for Fox")
        present = resolve_artifact(project, task["artifact"]).exists()
        if not present and not blocked:
            raise PursuitError(
                f"The artifact {task['artifact']} does not exist. Write it, or report with --blocked and say what stops you"
            )
        current.update(reported_at=time.time(), summary=summary.strip(), blocked=blocked, artifact_present=present)
        if artifact_sha256 is not None:
            current["artifact_sha256"] = artifact_sha256

    return _update(project, task_id, change, "report", relay_event)


def _reported(task: dict) -> None:
    if task["rounds"][-1].get("reported_at") is None:
        raise PursuitError(
            f"{task['session']} has not reported round {len(task['rounds'])} of {task['id']} yet. "
            "Wait for it, or look at its screen"
        )


def accept(project: str, task_id: str, checked: str, *, relay_event: str) -> dict:
    """Accept the current round's result. Raises PursuitError."""
    if not checked.strip():
        raise PursuitError("Accepting needs --checked: what you verified yourself, against which criteria")

    def change(task):
        _reported(task)
        if not resolve_artifact(project, task["artifact"]).exists():
            raise PursuitError(f"The artifact {task['artifact']} does not exist, so the result can't be accepted")
        task.update(status="accepted", closed_at=time.time(), checked=checked.strip())

    return _update(project, task_id, change, "accept", relay_event)


def reject(project: str, task_id: str, feedback: str, *, relay_event: str) -> dict:
    """Send the result back for another round. Raises PursuitError, also when the rounds are used up."""
    if not feedback.strip():
        raise PursuitError("Feedback is needed: which criterion failed, and what to change")

    def change(task):
        _reported(task)
        if len(task["rounds"]) >= MAX_ROUNDS:
            raise PursuitError(
                f"{task['id']} has used all {MAX_ROUNDS} rounds. Close it with agentop relay task fail {task['id']} "
                "--note … --request-id …, then ask Paxton to replan or raise an owner decision"
            )
        task["rounds"][-1]["feedback"] = feedback.strip()
        task["rounds"].append({"sent_at": time.time()})

    return _update(project, task_id, change, "reject", relay_event)


def fail(project: str, task_id: str, note: str, *, relay_event: str) -> dict:
    if not note.strip():
        raise PursuitError("Failing needs --note: what is missing, and what you will do instead")

    def change(task):
        task.update(status="failed", closed_at=time.time(), note=note.strip())

    return _update(project, task_id, change, "fail", relay_event)


