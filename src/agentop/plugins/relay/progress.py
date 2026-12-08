"""Read-only Progress Viewer data from current Relay records and legacy history."""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import time
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from agentop.core import Projects

from . import engine, results, track

MAX_DOC_BYTES = 1_000_000
# One journal line or one EXECUTION entry; files are streamed, so records past any size stay readable.
MAX_RECORD_BYTES = 256_000
MAX_STREAM_BYTES = 64_000_000
MAX_SNAPSHOT_BYTES = 64_000_000
MAX_ROUNDS = 100
MAX_FIELD_CHARS = 100_000
STATUSES = ("open", "accepted", "failed")
EVENTS = ("open", "report", "reject", "accept", "fail")

_N = r"\d{1,9}"
_EXECUTION = re.compile(rf"^EXECUTION_M({_N})\.md$")
_TASK_HEAD = re.compile(rf"^(P{_N}_M{_N}A{_N}-{_N})  session `([^`]*)`  (\S+)(?: \((.*)\))?\s*$")
_TASK_ID = re.compile(rf"^P({_N})_(M{_N}A{_N})-{_N}$")
_LOOSE_ID = re.compile(rf"^t{_N}$")
_ACTION = re.compile(rf"^M{_N}A{_N}$")
_NOTE_HEAD = re.compile(rf"^(P({_N})_(M({_N})A{_N}) note ({track.NOTE_ID}))  by: (\S+)\s*$")
_TIMES = re.compile(rf"^Opened (.+?)(?: · closed (.+?))? · rounds ({_N}) · (\S+)\s*$")
_OUT = re.compile(rf"^- round ({_N}): (BLOCKED: )?(.*)$")
_EVAL = re.compile(rf"^- round ({_N}) (rejected|accepted|failed): (.*)$")
_UNDECIDED = "- (not decided yet)"
_INPUT, _ITEM, _ARTIFACT = re.compile(r"Input: "), re.compile(r"- "), re.compile(r"Artifact: ")
_OUT_PREFIX = re.compile(rf"- round ({_N}): ")
_EVAL_PREFIX = re.compile(rf"- round ({_N}) (rejected|accepted|failed): ")


@contextmanager
def _shared_lock(project: str):
    """The pursuit lock, shared, so a reader never sees a task between its tasks.json and track writes."""
    path = Projects.meta_dir(project) / "pursuit.lock"
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


class _Reader:
    def __init__(self, project: str):
        self.base = Projects.folder(project).resolve()
        self.issues: list[str] = []

    def name(self, path: Path) -> str:
        return str(path.relative_to(self.base)) if path.is_relative_to(self.base) else path.name

    def inside(self, path: Path) -> Path | None:
        try:
            resolved = path.resolve()
        except OSError:
            return None
        if resolved != self.base and self.base not in resolved.parents:
            self.issues.append(f"{self.name(path)} points outside the project; skipped")
            return None
        return resolved

    def _open(self, path: Path, *, metadata: bool = False):
        resolved = self.inside(path)
        if resolved is not None and not metadata and Projects.META_DIR in resolved.relative_to(self.base).parts:
            self.issues.append(f"{self.name(path)} points into .project; skipped")
            return None
        if resolved is None or not resolved.is_file():
            return None
        try:
            return open(resolved, "rb")
        except OSError:
            return None

    def text(self, path: Path, limit: int = MAX_DOC_BYTES, *, metadata: bool = False) -> str | None:
        f = self._open(path, metadata=metadata)
        if f is None:
            return None
        with f:
            data = f.read(limit + 1)
        if len(data) > limit:
            self.issues.append(f"{self.name(path)} is over {limit} bytes; only its start is shown")
            data = data[:limit]
        return data.decode("utf-8", errors="replace")

    def lines(self, path: Path):
        """The file's lines, decoded; a line over MAX_RECORD_BYTES comes as None, and reading stops at MAX_STREAM_BYTES."""
        f = self._open(path)
        if f is None:
            return
        total = 0
        with f:
            while True:
                line = f.readline(MAX_RECORD_BYTES + 1)
                if not line:
                    return
                total += len(line)
                if len(line) > MAX_RECORD_BYTES and not line.endswith(b"\n"):
                    while (rest := f.readline(MAX_RECORD_BYTES)) and not rest.endswith(b"\n"):
                        total += len(rest)
                    total += len(rest)
                    yield None
                else:
                    yield line.rstrip(b"\r\n").decode("utf-8", errors="replace")
                if total > MAX_STREAM_BYTES:
                    self.issues.append(f"{self.name(path)} is over {MAX_STREAM_BYTES} bytes; the rest isn't read")
                    return


def _minute(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return time.mktime(time.strptime(text.strip(), "%Y-%m-%d %H:%M"))
    except (ValueError, OverflowError):
        return None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= MAX_ROUNDS else None


def _text(value) -> str | None:
    return value[:MAX_FIELD_CHARS] if isinstance(value, str) and value else None


def _generation(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _id_in(tid, n: int) -> bool:
    """A task ID that belongs to direction n: P{n}_M{m}A{a}-{k}, or t{k} (its direction is recorded beside it)."""
    if not isinstance(tid, str):
        return False
    found = _TASK_ID.match(tid)
    return int(found[1]) == n if found else bool(_LOOSE_ID.match(tid))


# --- Markdown ---


class _Misfit(Exception):
    pass


def _new_entry(head: re.Match, raw: str) -> dict:
    return {"id": head[1], "session": head[2], "tool": head[3], "model": head[4], "raw": raw, "ambiguous": False,
            "opened_at": None, "closed_minute": None, "rounds_count": None, "md_status": None,
            "input": None, "rounds": [], "checked": None, "note": None}


def _times(entry: dict, line: str | None) -> bool:
    times = _TIMES.match(line or "")
    if not times or not _count(int(times[3])):
        return False
    entry.update(opened_at=_minute(times[1]), closed_minute=times[2], rounds_count=int(times[3]), md_status=times[4])
    return True


def parse_task_entry(heading: str, lines: list[str], counts: list[str] | None = None,
                     reported: frozenset[int] = frozenset()) -> dict | None:
    """A task entry's fields: by its record's counts, or by layout for one without; `ambiguous` when they can't all be read."""
    head = _TASK_HEAD.match(heading)
    if not head:
        return None
    lines = list(lines)
    while lines and not lines[-1].strip():
        lines.pop()
    if counts is not None:
        entry = _counted(head, lines, counts)
        if entry is not None:
            return entry
    entry = _legacy(head, lines, reported)
    entry["ambiguous"] = entry["ambiguous"] or counts is not None
    return entry


def _counted(head: re.Match, lines: list[str], counts: list[str]) -> dict | None:
    """The fields of an entry written with its record, each field exactly the lines it counts; None when they don't fit."""
    entry = _new_entry(head, "\n".join(lines))
    sizes = [(int(c.rstrip("b")), c.endswith("b")) for c in counts]
    pos = 2

    def at() -> str | None:
        return lines[pos] if pos < len(lines) else None

    def take(pattern: re.Pattern) -> tuple[re.Match, str, bool]:
        nonlocal pos
        found = pattern.match(at() or "")
        if not found or not sizes or not 0 < sizes[0][0] <= len(lines) - pos:
            raise _Misfit
        size, marked = sizes.pop(0)
        text, pos = "\n".join(lines[pos:pos + size])[found.end():], pos + size
        return found, text, marked

    def expect(line: str) -> None:
        nonlocal pos
        if at() != line:
            raise _Misfit
        pos += 1

    rounds: dict[int, dict] = {}
    try:
        if not _times(entry, lines[1] if len(lines) > 1 else None):
            raise _Misfit
        expect("")
        goal = take(_INPUT)[1]
        accept = []
        while (at() or "").startswith("- "):
            accept.append(take(_ITEM)[1])
        artifact = take(_ARTIFACT)[1]
        brief = None
        if (at() or "").startswith("Brief: "):
            brief, pos = at()[len("Brief: "):], pos + 1
        entry["input"] = {"goal": goal, "accept": accept, "artifact": artifact, "brief": brief}
        expect("")
        expect("Output:")
        if at() == "- (no report yet)":
            pos += 1
        while at() not in (None, ""):
            found, text, blocked = take(_OUT_PREFIX)
            n = _count(int(found[1]))
            if n is None or n in rounds or (blocked and not text.startswith("BLOCKED: ")):
                raise _Misfit
            rounds[n] = {"round": n, "summary": text[len("BLOCKED: "):] if blocked else text, "blocked": blocked}
        expect("")
        expect("Evaluation:")
        if at() == _UNDECIDED:
            pos += 1
        while at() is not None:
            found, text, _ = take(_EVAL_PREFIX)
            n = _count(int(found[1]))
            if n is None:
                raise _Misfit
            key = {"rejected": "feedback", "accepted": "checked", "failed": "note"}[found[2]]
            (rounds.setdefault(n, {"round": n}) if key == "feedback" else entry)[key] = text
        if sizes:
            raise _Misfit
    except _Misfit:
        return None
    count = max([entry["rounds_count"], *rounds])
    entry["rounds"] = [rounds.get(n, {"round": n}) for n in range(1, count + 1)]
    return entry


MAX_LEGACY_READINGS = 64


def _legacy(head: re.Match, lines: list[str], reported: frozenset[int]) -> dict:
    """An entry an older writer left, read by layout: the one reading that reproduces it, or ambiguous.

    That writer replaced an entry only up to the first '## ' line after its heading, so each earlier write holding
    one left the rest of itself after the next; those leftovers follow from the entry's own fields. A reading places
    each item the writer gives this many rounds and this status on one of its marker lines, and counts only when its
    fields render back to exactly the entry's own text. Two such readings, or none, leave the entry as written.
    `reported` holds the rounds the journal has a report for: whether a failed task's last round was reported.
    """
    raw = "\n".join(lines).strip()
    base = _new_entry(head, raw)
    out_at = _output_at(lines)
    given = _parse_input(lines[2:out_at]) if out_at is not None else None
    marks = _evaluation_marks(lines)
    fits, tried = [], 0
    if _times(base, lines[1] if len(lines) > 1 else None) and given is not None:
        for mark in marks:
            for outs, evals in _splits(lines, out_at, mark, base["rounds_count"], base["md_status"], reported):
                tried += 1
                if tried > MAX_LEGACY_READINGS:
                    return _as_written(head, lines, raw, marks)
                whole = _reading(base, given, lines, mark, outs, evals, len(lines))
                tail = _leftovers(whole)
                end = len(lines) - len(tail) - 1 if tail else len(lines)
                if (tail and lines[end:] != ["", *tail]) or any(i >= end for i, *_ in evals) or end < mark + 2:
                    continue
                if not evals and end != mark + 2:
                    continue
                entry = _reading(base, given, lines, mark, outs, evals, end)
                if _leftovers(entry) == tail and _renders(entry, lines[:end]):
                    fits.append(entry)
    return fits[0] if len(fits) == 1 else _as_written(head, lines, raw, marks)


def _as_written(head: re.Match, lines: list[str], raw: str, marks: list[int]) -> dict:
    entry = _sections(head, lines, raw, marks[0] if marks else None)
    entry["ambiguous"] = True
    return entry


def _splits(lines: list[str], out_at: int, mark: int, n: int, status: str, journal: frozenset[int]):
    """Each placement of the writer's items: reports of rounds 1..n-1 and of round n once reported, each rejection
    (every round before the last was reported and rejected), then the closing decision of round n."""
    closing = status if status in ("accepted", "failed") else None
    reported = {"open": [n - 1], "reported": [n], "accepted": [n], "failed": [n] if n in journal else [n - 1, n]}.get(status, [])
    evals = [(k, "rejected") for k in range(1, n)] + ([(n, closing)] if closing else [])
    eval_places = list(islice(_places(lines, mark + 1, len(lines), [f"- round {k} {kind}: " for k, kind in evals],
                                      _UNDECIDED, False), MAX_LEGACY_READINGS + 1))
    for m in reported:
        for outs in _places(lines, out_at + 1, mark - 1, [f"- round {k}: " for k in range(1, m + 1)], "- (no report yet)", True):
            for places in eval_places:
                yield [(i, k + 1) for k, i in enumerate(outs)], [(i, *evals[k]) for k, i in enumerate(places)]


def _places(lines: list[str], start: int, stop: int, prefixes: list[str], empty: str, exact: bool):
    """Increasing lines from `start`, before `stop`, starting with each prefix in turn; [] when there are none."""
    if not prefixes:
        if start < len(lines) and lines[start] == empty and (not exact or start + 1 == stop):
            yield []
        return
    found: dict[str, list[int]] = {}
    for i in range(start, stop):
        hit = _OUT_PREFIX.match(lines[i]) or _EVAL_PREFIX.match(lines[i])
        if hit:
            found.setdefault(hit[0], []).append(i)
    latest, bound = [0] * len(prefixes), stop
    for j in range(len(prefixes) - 1, -1, -1):
        options = [i for i in found.get(prefixes[j], []) if i < bound]
        if not options:
            return
        latest[j] = bound = options[-1]

    def walk(j: int, after: int):
        if j == len(prefixes):
            yield []
            return
        for i in found[prefixes[j]]:
            if (i == start if j == 0 else after < i) and i <= latest[j]:
                for rest in walk(j + 1, i):
                    yield [i, *rest]

    yield from walk(0, start)


def _reading(base: dict, given: dict, lines: list[str], mark: int, outs: list, evals: list, end: int) -> dict:
    """The entry's fields with its items on these lines, and its own text ending at line `end`."""
    entry = {**base, "input": given}
    rounds: dict[int, dict] = {}
    for (i, k), stop in zip(outs, [i for i, _ in outs[1:]] + [mark - 1]):
        text = "\n".join(lines[i:stop])[len(f"- round {k}: "):].strip()
        blocked = text.startswith("BLOCKED: ")
        rounds[k] = {"round": k, "summary": text[len("BLOCKED: "):] if blocked else text, "blocked": blocked}
    for (i, k, kind), stop in zip(evals, [i for i, *_ in evals[1:]] + [end]):
        text = "\n".join(lines[i:stop])[len(f"- round {k} {kind}: "):].strip()
        if kind == "rejected":
            rounds.setdefault(k, {"round": k})["feedback"] = text
        else:
            entry["checked" if kind == "accepted" else "note"] = text
    count = max([entry["rounds_count"], *rounds])
    entry["rounds"] = [rounds.get(k, {"round": k}) for k in range(1, count + 1)]
    return entry


def _as_task(entry: dict, rounds: list[dict]) -> dict:
    status = "accepted" if entry["checked"] is not None else "failed" if entry["note"] is not None else "open"
    return {"id": entry["id"], "session": entry["session"], "tool": entry["tool"], "model": entry["model"],
            "opened_at": None, "status": status, "checked": entry["checked"], "note": entry["note"],
            **entry["input"], "rounds": rounds}


def _renders(entry: dict, lines: list[str]) -> bool:
    """Whether the fields render back to exactly these lines, the times line's dates aside."""
    if not entry["rounds"]:
        return False
    rounds = [{k: r.get(k) for k in ("summary", "blocked", "feedback")} for r in entry["rounds"]]
    task = _as_task(entry, rounds)
    rendered, _ = track.task_lines(task)
    status = task["status"] if task["status"] != "open" else "reported" if rounds[-1].get("summary") else "open"
    times = (entry["closed_minute"] is None or task["status"] != "open") and (
        entry["rounds_count"], entry["md_status"]) == (len(rounds), status)
    return times and len(rendered) == len(lines) and rendered[0] == lines[0] and rendered[2:] == lines[2:]


def _leftovers(entry: dict) -> list[str]:
    """The lines the older writer left after this entry: each earlier write from its first '## ' line on, newest first."""
    writes: list[list[dict]] = [[{}]]
    for r, now in enumerate(entry["rounds"], 1):
        done = [{k: x.get(k) for k in ("summary", "blocked", "feedback")} for x in entry["rounds"][:r - 1]]
        if now.get("summary"):
            writes.append([*done, {"summary": now["summary"], "blocked": now.get("blocked")}])
        if now.get("feedback"):
            writes.append([*done, {k: now.get(k) for k in ("summary", "blocked", "feedback")}])
    if entry["checked"] is None and entry["note"] is None:
        writes.pop()
    tail: list[str] = []
    for rounds in reversed(writes):
        lines, _ = track.task_lines({**_as_task(entry, rounds), "status": "open"})
        first = next((i for i in range(1, len(lines)) if lines[i].startswith("## ")), None)
        if first is not None:
            tail += ([""] if tail else []) + lines[first:]
    return tail


def _sections(head: re.Match, lines: list[str], raw: str, mark: int | None) -> dict:
    """The entry read by its layout, with its Evaluation section at line `mark`."""
    entry = _new_entry(head, raw)
    if not _times(entry, lines[1] if len(lines) > 1 else None):
        entry["ambiguous"] = True
    out_at = _output_at(lines)
    if out_at is None or mark is None or not out_at < mark < len(lines) - 1:
        entry["ambiguous"] = True
        return entry
    lines, out_at, eval_at = lines[1:], out_at - 1, mark - 1
    entry["input"] = _parse_input(lines[1:out_at])
    if entry["input"] is None:
        entry["ambiguous"] = True
    rounds: dict[int, dict] = {}
    last = None
    for line in lines[out_at + 1:eval_at]:
        found = _OUT.match(line)
        if found and _count(int(found[1])):
            last = rounds.setdefault(int(found[1]), {"round": int(found[1])})
            last.update(summary=found[3], blocked=bool(found[2]))
        elif found:
            entry["ambiguous"], last = True, None
        elif last is not None:
            last["summary"] += "\n" + line
    last, last_key, latest = None, None, 0
    for line in lines[eval_at + 1:]:
        found = _EVAL.match(line)
        if found and _count(int(found[1])):
            n, kind, text = int(found[1]), found[2], found[3]
            key = {"rejected": "feedback", "accepted": "checked", "failed": "note"}[kind]
            holder = rounds.get(n, {}) if key == "feedback" else entry
            if last is not None and (last_key in ("checked", "note") or n < latest or holder.get(key) is not None):
                # After the closing decision, or an earlier or repeated one: text of the field before it.
                last[last_key] += "\n" + line
                continue
            last, last_key, latest = rounds.setdefault(n, {"round": n}) if key == "feedback" else entry, key, n
            last[key] = text
        elif found:
            entry["ambiguous"], last = True, None
        elif last is not None:
            last[last_key] += "\n" + line
    for key, holder in [("checked", entry), ("note", entry), *(("summary", r) for r in rounds.values()),
                        *(("feedback", r) for r in rounds.values())]:
        if isinstance(holder.get(key), str):
            holder[key] = holder[key].strip()
    count = max([entry["rounds_count"] or 0, *rounds])
    entry["rounds"] = [rounds.get(n, {"round": n}) for n in range(1, count + 1)]
    return entry


def _output_at(lines: list[str]) -> int | None:
    return lines.index("Output:") if "Output:" in lines else None


def _evaluation_marks(lines: list[str]) -> list[int]:
    """The lines that may open the Evaluation section: 'Evaluation:' after a blank line, followed by a writer's bullet."""
    out_at = _output_at(lines)
    if out_at is None:
        return []
    return [i for i in range(out_at + 2, len(lines) - 1)
            if lines[i] == "Evaluation:" and lines[i - 1] == ""
            and (_EVAL.match(lines[i + 1]) or lines[i + 1] == _UNDECIDED)]


def _parse_input(lines: list[str]) -> dict | None:
    while lines and not lines[0].strip():
        lines = lines[1:]
    if not lines or not lines[0].startswith("Input: "):
        return None
    artifact_at = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("Artifact: ")), None)
    if artifact_at is None:
        return None
    body = lines[:artifact_at]
    first_bullet = next((i for i, line in enumerate(body) if line.startswith("- ")), len(body))
    goal = "\n".join(body[:first_bullet])[len("Input: "):]
    accept: list[str] = []
    for line in body[first_bullet:]:
        if line.startswith("- "):
            accept.append(line[2:])
        elif accept:
            accept[-1] += "\n" + line
    brief = next((line[len("Brief: "):] for line in lines[artifact_at + 1:] if line.startswith("Brief: ")), None)
    return {"goal": goal, "accept": accept, "artifact": lines[artifact_at][len("Artifact: "):], "brief": brief}


def _parse_note(heading: str, lines: list[str], generation: int) -> dict | None:
    head = _NOTE_HEAD.match(heading)
    if not head:
        return None
    lines = lines[1:]
    date = lines[0].strip() if lines else ""
    return {"id": head[1], "generation": int(head[2]), "action": head[3], "milestone": int(head[4]),
            "number": int(head[5]) if head[5].isdecimal() else 0, "by": head[6], "recorded": date, "recorded_at": _minute(date),
            "body": "\n".join(lines[1:]).strip()}


def _bare_entry(tid: str, raw: str | None) -> dict:
    return {"id": tid, "raw": raw, "ambiguous": raw is not None, "rounds": [], "input": None, "md_status": None,
            "closed_minute": None, "rounds_count": None, "opened_at": None, "session": None, "tool": None,
            "model": None, "checked": None, "note": None}


def _execution(reader: _Reader, path: Path, n: int, entries: dict, notes: list, events: dict[str, list[dict]]) -> None:
    where = reader.name(path)
    for found in track.split_entries(reader.lines(path), MAX_RECORD_BYTES):
        if found["id"] is None:
            reader.issues.append(f"{where}: line {found['start'] + 1} is outside any entry; skipped")
            continue
        heading, lines, eid = found["heading"], found["lines"], found["id"]
        tid = eid if _TASK_ID.match(eid) else None
        if int(re.match(r"P(\d+)", eid)[1]) != n:
            reader.issues.append(f"{where}: '{heading[:60]}' belongs to another direction; skipped")
            continue
        if lines is None:
            reader.issues.append(f"{where}: '{heading[:60]}' is over {MAX_RECORD_BYTES} bytes; its text isn't shown")
            if tid:
                entries.setdefault(tid, _bare_entry(tid, None))
            continue
        if _NOTE_HEAD.match(heading):
            notes.append(_parse_note(heading, lines, n))
            continue
        reported = frozenset(e["round"] for e in events.get(eid, []) if e["event"] == "report" and e["round"])
        entry = parse_task_entry(heading, lines, found["counts"], reported)
        if entry is not None:
            entry["ambiguous"] = entry["ambiguous"] or found["edited"]
            entries[entry["id"]] = entry
        elif tid:
            entry = entries.setdefault(tid, _bare_entry(tid, "\n".join(lines).strip()))
        else:
            reader.issues.append(f"{where}: an entry '## {heading[:60]}' isn't a task or a note; skipped")
            continue
        if entry["ambiguous"]:
            reader.issues.append(f"{where}: {entry['id']}'s entry can't be read unambiguously; its text is shown as written")


# --- tasks.jsonl and tasks.json ---


def _clean_event(event) -> tuple[dict | None, bool]:
    """The event's fields the reader uses, checked; (None, _) when it can't be joined, and whether a field was dropped."""
    if not isinstance(event, dict):
        return None, False
    n = _generation(event.get("direction"))
    if n is None or not _id_in(event.get("id"), n):
        return None, False
    fields = {
        "id": event["id"], "direction": n,
        "event": event.get("event") if event.get("event") in EVENTS else None,
        "status": event.get("status") if event.get("status") in STATUSES else None,
        "at": _number(event.get("at")),
        "round": _count(event.get("round")),
        "action": event.get("action") if isinstance(event.get("action"), str) and _ACTION.match(event["action"]) else None,
        "session": _text(event.get("session")),
    }
    dropped = any(event.get(k) is not None and fields[k] is None for k in ("event", "status", "at", "round", "action", "session"))
    return fields, dropped


def _journal(reader: _Reader, project: str, n: int) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    bad = oversized = dropped = 0
    for line in reader.lines(track.root(project) / "tasks.jsonl"):
        if line is None:
            oversized += 1
            continue
        if not line.strip():
            continue
        try:
            event, lost = _clean_event(json.loads(line))
        except (ValueError, RecursionError):
            event, lost = None, False
        if event is None:
            bad += 1
            continue
        dropped += lost
        if event["direction"] == n:
            found.setdefault(event["id"], []).append(event)
    for count, what in ((bad, "unreadable"), (oversized, f"over {MAX_RECORD_BYTES} bytes")):
        if count:
            reader.issues.append(f"track/tasks.jsonl has {count} line{'s' if count > 1 else ''} {what}; skipped")
    if dropped:
        reader.issues.append(f"track/tasks.jsonl has {dropped} line{'s' if dropped > 1 else ''} with invalid fields; those fields are ignored")
    return found


def _snapshot(reader: _Reader, project: str) -> list[dict] | None:
    """tasks.json's tasks, or None when it is missing or unreadable."""
    path = Projects.meta_dir(project) / "tasks.json"
    f = reader._open(path, metadata=True)
    if f is None:
        return None
    with f:
        data = f.read(MAX_SNAPSHOT_BYTES + 1)
    try:
        if len(data) > MAX_SNAPSHOT_BYTES:
            raise ValueError
        tasks = json.loads(data)["tasks"]
        if not isinstance(tasks, list):
            raise TypeError
    except (ValueError, KeyError, TypeError, RecursionError):
        reader.issues.append(".project/tasks.json is unreadable; tasks are shown from the track alone")
        return None
    return [t for t in tasks if isinstance(t, dict)]


def _from_snapshot(task: dict) -> dict:
    raw_rounds = task.get("rounds") if isinstance(task.get("rounds"), list) else []
    rounds = []
    for i, r in enumerate(raw_rounds[:MAX_ROUNDS], 1):
        r = r if isinstance(r, dict) else {}
        rounds.append({"round": i, "sent_at": _number(r.get("sent_at")), "reported_at": _number(r.get("reported_at")),
                       "summary": _text(r.get("summary")),
                       "blocked": r.get("blocked") if isinstance(r.get("blocked"), bool) else None,
                       "artifact_present": r.get("artifact_present") if isinstance(r.get("artifact_present"), bool) else None,
                       "feedback": _text(r.get("feedback"))})
    accept = task.get("accept")
    accept = [a for a in accept if isinstance(a, str)][:MAX_ROUNDS * 10] if isinstance(accept, list) else []
    return {
        "session": _text(task.get("session")), "tool": _text(task.get("tool")), "model": _text(task.get("model")),
        "action": task.get("action") if isinstance(task.get("action"), str) and _ACTION.match(task["action"]) else None,
        "status": task.get("status") if task.get("status") in STATUSES else None,
        "opened_at": _number(task.get("opened_at")), "closed_at": _number(task.get("closed_at")),
        "goal": _text(task.get("goal")), "accept": accept or None, "artifact": _text(task.get("artifact")),
        "brief": _text(task.get("brief")), "rounds": rounds,
        "checked": _text(task.get("checked")), "note": _text(task.get("note")),
    }


# --- rows ---


def _first(*values):
    return next((v for v in values if v is not None), None)


def _merge_input(stored: dict, entry: dict | None) -> dict | None:
    md = (entry or {}).get("input") or {}
    goal, artifact = _first(stored.get("goal"), md.get("goal")), _first(stored.get("artifact"), md.get("artifact"))
    accept, brief = _first(stored.get("accept"), md.get("accept")), _first(stored.get("brief"), md.get("brief"))
    if goal is None and artifact is None and not accept:
        return None
    return {"goal": goal or "", "accept": accept or [], "artifact": artifact or "", "brief": brief}


def _merge_rounds(stored: list[dict], md: list[dict], count: int) -> list[dict]:
    rounds = []
    for i in range(1, count + 1):
        s = stored[i - 1] if i <= len(stored) else {}
        m = md[i - 1] if i <= len(md) else {}
        rounds.append({
            "round": i, "sent_at": s.get("sent_at"), "reported_at": s.get("reported_at"),
            "summary": _first(s.get("summary"), m.get("summary")),
            "blocked": bool(_first(s.get("blocked"), m.get("blocked"))),
            "artifact_present": s.get("artifact_present"),
            "feedback": _first(s.get("feedback"), m.get("feedback")),
        })
    return rounds


def _task_row(tid: str, n: int, entry: dict | None, events: list[dict], raw_stored: dict | None) -> dict:
    sources = [name for name, have in (("markdown", entry), ("journal", events), ("tasks.json", raw_stored)) if have]
    stored = _from_snapshot(raw_stored) if raw_stored else {}
    md = entry or {}
    last = events[-1] if events else {}
    closings = [e for e in events if e["event"] in ("accept", "fail")]
    closing = closings[-1] if closings else None
    closed_event_at = next((e["at"] for e in reversed(closings) if e["at"] is not None), None)
    opening = next((e for e in events if e["event"] == "open"), None)
    md_status = {"reported": "open"}.get(md.get("md_status"), md.get("md_status"))
    md_status = md_status if md_status in STATUSES else None

    status = _first(last.get("status"), stored.get("status"), md_status)
    if closing and closing["status"] in ("accepted", "failed"):
        status = closing["status"]
    closed_at, approximate = _first(closed_event_at, stored.get("closed_at")), False
    if closed_at is None and status not in (None, "open"):
        closed_at = _minute(md.get("closed_minute"))
        approximate = closed_at is not None
    if status == "open":
        closed_at, approximate = None, False

    journal_rounds = max((e["round"] or 0 for e in events), default=0)
    count = min(MAX_ROUNDS, max(len(stored.get("rounds", [])), len(md.get("rounds", [])), journal_rounds, md.get("rounds_count") or 0))
    rounds = _merge_rounds(stored.get("rounds", []), md.get("rounds", []), count)
    current = rounds[-1] if rounds else {}
    reported = bool(current.get("summary") or current.get("reported_at")) or last.get("event") == "report" or (
        md.get("md_status") == "reported" and not events)
    if status == "open":
        state = "awaiting review" if reported else "awaiting report"
    else:
        state = status or "unknown"

    action = _first(last.get("action"), (opening or {}).get("action"), stored.get("action"))
    if action is None and _TASK_ID.match(tid):
        action = _TASK_ID.match(tid)[2]
    opened_at = _first(stored.get("opened_at"), (opening or {}).get("at"))
    return {
        "id": tid, "generation": n, "action": action, "unlinked": action is None,
        "session": _first(stored.get("session"), md.get("session"), last.get("session")),
        "tool": _first(stored.get("tool"), md.get("tool")), "model": _first(stored.get("model"), md.get("model")),
        "status": status, "state": state, "blocked": bool(current.get("blocked")) and status == "open" and reported,
        "opened_at": _first(opened_at, md.get("opened_at")),
        "opened_approx": opened_at is None and md.get("opened_at") is not None,
        "closed_at": closed_at, "closed_approx": approximate,
        "input": _merge_input(stored, entry), "rounds": rounds,
        "checked": _first(stored.get("checked"), md.get("checked")), "note": _first(stored.get("note"), md.get("note")),
        "sources": sources,
        "raw": md.get("raw") if md.get("ambiguous") else None,
    }


def _closed_key(row: dict):
    return (row["closed_at"] is None, -(row["closed_at"] or 0), row["id"])


def _open_key(row: dict):
    return (row["opened_at"] is None, -(row["opened_at"] or 0), row["id"])


def generations(reader: _Reader, project: str) -> list[int]:
    folder = track.root(project)
    if reader.inside(folder) is None or not folder.is_dir():
        return []
    return sorted((int(p.name) for p in folder.iterdir()
                   if re.fullmatch(_N, p.name) and int(p.name) > 0 and p.is_dir() and reader.inside(p) is not None),
                  reverse=True)


@contextmanager
def _relay_lock(project):
    try:
        fd = os.open(Projects.meta_dir(project) / 'relay.lock', os.O_RDONLY)
    except FileNotFoundError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def read(project: str, wanted: int | None = None) -> dict:
    """The progress of one direction, the current one by default; a direction that isn't there falls back to it."""
    with _relay_lock(project):
        reader = _Reader(project)
        path = Projects.meta_dir(project) / 'relay.json'
        raw = reader.text(path, MAX_SNAPSHOT_BYTES, metadata=True)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        if not isinstance(data, dict) or data.get('schema_version') != 2 or not isinstance(data.get('plans'), dict):
            data = engine.fresh()
        current = None
        found = []
        try:
            if data['plans']:
                found = sorted(set(generations(reader, project)) | {int(p[1:]) for p in data['plans']}, reverse=True)
                current = int(data['current_plan'][1:]) if data.get('current_plan') in data['plans'] else found[0]
                n = wanted if wanted in found else current
                if f'P{n}' in data['plans']:
                    return _current(project, data, n, found, wanted, reader, current)
        except (ValueError, KeyError, TypeError, AttributeError):
            reader.issues.append('relay.json has unreadable records; skipped')
    with _shared_lock(project):
        result = _read(project, wanted)
        result['issues'].extend(reader.issues)
        if current is not None:
            result.update(current=current, generations=found)
        return result


def _current(project, data, n, found, wanted, reader, current):
    p = data['plans'][f'P{n}']
    folder = track.gen_dir(project, n)
    rows = []
    for w in data['workers'].values():
        if w['plan'] != p['id'] or not w['action']:
            continue
        try:
            reported = bool(w['rounds'][-1].get('reported_at'))
            rows.append({**w, 'generation': n, 'unlinked': False,
                         'state': ('awaiting review' if reported else 'awaiting report') if w['status'] == 'open' else w['status'],
                         'blocked': bool(w['rounds'][-1].get('blocked')), 'closed_at': w.get('closed_at'),
                         'opened_approx': False, 'closed_approx': False, 'checked': w.get('checked'), 'note': w.get('note'),
                         'input': {'goal': w['goal'], 'accept': w['acceptance'], 'brief': w['brief'], 'artifact': w['artifact']},
                         'sources': ['relay.json'], 'raw': None})
        except (KeyError, TypeError, IndexError):
            reader.issues.append(f'{w.get("id", "Worker")}: unreadable record; skipped')
    files = results.by_action(project, n, None, rows)
    by_ref = {r['ref']: r for r in files['actions']}
    action_rows = [{**a, 'ref': a['id'], 'results': by_ref.pop(a['id'], {}).get('results', [])}
                   for a in engine.actions(p).values()]
    direction = reader.text(folder / 'DIRECTION.md')
    plan_text = reader.text(folder / 'PLAN.md')
    return {'project': project, 'generation': n, 'generations': found, 'current': current,
            'fallback': wanted is not None and wanted != n,
            'direction': direction, 'plan': plan_text,
            'direction_placeholder': False, 'active': sorted([w for w in rows if w['status'] == 'open'], key=_open_key),
            'completed': sorted([w for w in rows if w['status'] != 'open'], key=_closed_key), 'notes': [],
            'actions': action_rows + list(by_ref.values()), 'results_truncated': files['results_truncated'],
            'issues': reader.issues, 'legacy': False,
            'missing': {'track': False, 'direction': direction is None, 'plan': plan_text is None, 'executions': not rows}}


def _placeholder(direction: str) -> bool:
    body = track._section(direction, "Direction")
    return not body or body == track.DIRECTION_PLACEHOLDER


def _read(project: str, wanted: int | None) -> dict:
    reader = _Reader(project)
    found = generations(reader, project)
    current = found[0] if found else 0
    n = wanted if wanted in found else current
    result = {
        "project": project, "generations": found, "current": current, "generation": n,
        "fallback": wanted is not None and wanted != n,
        "direction": None, "direction_placeholder": False, "plan": None,
        "active": [], "completed": [], "notes": [], "issues": reader.issues,
        "missing": {"track": not found, "direction": True, "plan": True, "executions": True},
        "legacy": False, "actions": [], "results_truncated": False,
    }
    stored = _snapshot(reader, project)
    if not found:
        result["legacy"] = bool(stored) or (Projects.folder(project) / track.STATE_FILE).is_file()
        return result

    folder = track.gen_dir(project, n)
    direction = reader.text(folder / "DIRECTION.md")
    plan = reader.text(folder / "PLAN.md")
    result.update(direction=direction, plan=plan)
    result["missing"].update(direction=direction is None, plan=plan is None)
    result["direction_placeholder"] = direction is not None and _placeholder(direction)

    events = _journal(reader, project, n)
    entries: dict[str, dict] = {}
    files = []
    if reader.inside(folder) is not None:
        files = sorted((p for p in folder.iterdir() if _EXECUTION.match(p.name)), key=lambda p: int(_EXECUTION.match(p.name)[1]))
    for path in files:
        if reader.inside(path) is None or not path.is_file():
            continue
        result["missing"]["executions"] = False
        _execution(reader, path, n, entries, result["notes"], events)

    snapshot: dict[str, dict] = {}
    for task in stored or []:
        if _generation(task.get("direction")) == n and _id_in(task.get("id"), n):
            snapshot[task["id"]] = task

    for tid in dict.fromkeys([*entries, *events, *snapshot]):
        try:
            row = _task_row(tid, n, entries.get(tid), events.get(tid, []), snapshot.get(tid))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            reader.issues.append(f"{tid}: its records couldn't be read together; skipped")
            continue
        (result["active"] if row["status"] == "open" else result["completed"]).append(row)
    result["active"].sort(key=_open_key)
    result["completed"].sort(key=_closed_key)
    result["notes"].sort(key=lambda note: (note["recorded_at"] is None, -(note["recorded_at"] or 0), -note["number"], note["id"]))
    result.update(results.by_action(project, n, plan, result["active"] + result["completed"]))
    return result
