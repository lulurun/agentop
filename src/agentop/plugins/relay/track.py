"""Paths and Markdown plan parsing for a project's track."""

from __future__ import annotations

import re
from pathlib import Path

from agentop.core import Projects

TRACK_DIR = "track"
DIRECTION_PLACEHOLDER = '(What the project pursues now, and what "done" means.)'


_MILESTONE = re.compile(r"^## M(\d+)\s+(.*?)\s*\[([^\]]*)\]\s*$")
_ACTION = re.compile(r"^- M(\d+)A(\d+)\s+(.*?)\s*\[([^\]]*)\](.*)$")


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
