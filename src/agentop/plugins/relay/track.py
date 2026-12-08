"""A project's track: its directions, their plans, and what each task did, in `<project>/track/<N>/`.

Read only: the retired commands wrote it, and the Progress Viewer still shows it. See docs/0_13_01_relay.md, section 9.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from agentop.core import Projects

TRACK_DIR = "track"
DIRECTION_PLACEHOLDER = '(What the project pursues now, and what "done" means.)'
STATE_FILE = "STATE.md"


_MILESTONE = re.compile(r"^## M(\d+)\s+(.*?)\s*\[([^\]]*)\]\s*$")
_ACTION = re.compile(r"^- M(\d+)A(\d+)\s+(.*?)\s*\[([^\]]*)\](.*)$")


def _when(at: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at else "—"


def root(project: str) -> Path:
    return Projects.folder(project) / TRACK_DIR


def gen_dir(project: str, n: int) -> Path:
    return root(project) / str(n)


def _section(text: str, heading: str) -> str:
    found = re.search(rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    return found.group(1).strip() if found else ""


def parse_plan(text: str) -> dict:
    plan = {"head": [], "milestones": []}
    milestone = action = None
    for line in text.splitlines():
        found = _MILESTONE.match(line)
        if found:
            milestone = {"m": int(found[1]), "title": found[2], "status": found[3].strip(), "body": [], "actions": []}
            plan["milestones"].append(milestone)
            action = None
            continue
        found = _ACTION.match(line) if milestone is not None else None
        if found:
            rest = found[5].strip()
            action = {
                "m": int(found[1]), "a": int(found[2]), "title": found[3], "status": found[4].strip(),
                "links": rest[1:].strip() if rest.startswith("→") else "",
                "tail": "" if rest.startswith("→") else rest,
                "notes": [],
            }
            milestone["actions"].append(action)
        elif action is not None and line.startswith("  ") and line.strip():
            action["notes"].append(line)
        elif milestone is not None:
            action = None
            milestone["body"].append(line)
        else:
            plan["head"].append(line)
    return plan


NOTE_ID = r"(?:\d{1,9}|relay-[0-9a-f]{24})"
_ENTRY_ID = rf"P\d{{1,9}}_M\d{{1,9}}A\d{{1,9}}(?:-\d{{1,9}}| note {NOTE_ID})"
ENTRY_HEAD = re.compile(rf"^## ({_ENTRY_ID})\s")
# Written before each entry, it counts the entry's lines and each free-text field's, so a report may hold any line.
RECORD = re.compile(rf"^<!-- agentop entry ({_ENTRY_ID}) lines (\d{{1,9}})(?: fields (\d{{1,9}}b?(?:,\d{{1,9}}b?)*))? -->$")


def split_entries(lines, limit: int | None = None):
    """Each entry of an EXECUTION file's lines, as a dict: id, heading, lines (None past `limit` bytes), start, end, counts.

    An entry after its record spans the lines it counts (counts is a list); one without a record, or one whose text
    no longer fits its record, runs to the next entry heading or record (counts None). A record with no entry after
    it, and text outside entries, come as dicts with id None.
    """
    cur, left, record, seen = None, 0, None, False

    def grow(line):
        cur["size"] += (limit or 0) + 1 if line is None else len(line) + 1
        if limit is not None and cur["size"] > limit:
            cur["lines"] = None
        elif cur["lines"] is not None:
            cur["lines"].append(line)

    def stray(start, line):
        return {"id": None, "start": start, "line": line}

    i = -1
    for i, line in enumerate(lines):
        if cur is not None and left:
            grow(line)
            left -= 1
            if not left:
                cur["end"] = i + 1
            continue
        if cur is not None and cur["end"] is not None:
            if line is not None and (line == "" or ENTRY_HEAD.match(line) or RECORD.match(line)):
                yield cur
                cur = None
            else:
                cur.update(counts=None, end=None, edited=True)
        found = RECORD.match(line) if line is not None else None
        head = ENTRY_HEAD.match(line) if line is not None else None
        if record is not None:
            rec, at = record
            record = None
            if head and head[1] == rec[1] and int(rec[2]) > 0:
                fields = rec[3].split(",") if rec[3] else []
                cur = {"id": head[1], "heading": line[3:], "lines": [], "size": 0, "start": at, "end": None,
                       "counts": fields, "edited": False}
                grow(line)
                left = int(rec[2]) - 1
                if not left:
                    cur["end"] = i + 1
                continue
            yield stray(at, rec[0])
        if found or head:
            if cur is not None:
                cur["end"] = i
                yield cur
                cur = None
            seen = True
            if found:
                record = (found, i)
                continue
            cur = {"id": head[1], "heading": line[3:], "lines": [], "size": 0, "start": i, "end": None,
                   "counts": None, "edited": False}
            grow(line)
        elif cur is not None:
            grow(line)
        elif seen and line != "":
            yield stray(i, line)
    if record is not None:
        yield stray(record[1], record[0][0])
    if cur is not None:
        if left:
            cur.update(counts=None, edited=True)
        cur["end"] = i + 1
        yield cur


def _block(text) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def task_lines(task: dict) -> tuple[list[str], list[str]]:
    """The entry's Markdown lines, and the line count of each free-text field in order ('b' marks a blocked report)."""
    counts: list[str] = []

    def field(prefix: str, text, mark: str = "") -> list[str]:
        part = (prefix + _block(text)).split("\n")
        counts.append(f"{len(part)}{mark}")
        return part

    rounds = task["rounds"]
    tool = task["tool"] + (f" ({task['model']})" if task.get("model") else "")
    status = task["status"] if task["status"] != "open" else ("reported" if rounds[-1].get("reported_at") else "open")
    times = f"Opened {_when(task['opened_at'])}" + (f" · closed {_when(task['closed_at'])}" if task.get("closed_at") else "")
    lines = [f"## {task['id']}  session `{task['session']}`  {tool}", f"{times} · rounds {len(rounds)} · {status}", ""]
    lines += field("Input: ", task["goal"])
    for c in task["accept"]:
        lines += field("- ", c)
    lines += field("Artifact: ", task["artifact"])
    if task.get("brief"):
        lines.append("Brief: " + " / ".join(task["brief"].strip().splitlines()[:3]))
    lines += ["", "Output:"]
    reported = [(i, r) for i, r in enumerate(rounds, 1) if r.get("summary")]
    for i, r in reported:
        blocked = bool(r.get("blocked"))
        lines += field(f"- round {i}: {'BLOCKED: ' if blocked else ''}", r["summary"], "b" if blocked else "")
    if not reported:
        lines.append("- (no report yet)")
    lines += ["", "Evaluation:"]
    decided = False
    for i, r in enumerate(rounds, 1):
        if r.get("feedback"):
            lines += field(f"- round {i} rejected: ", r["feedback"])
            decided = True
    if task["status"] in ("accepted", "failed"):
        lines += field(f"- round {len(rounds)} {task['status']}: ", task.get("checked" if task["status"] == "accepted" else "note", ""))
        decided = True
    if not decided:
        lines.append("- (not decided yet)")
    return "\n".join(lines).split("\n"), counts
