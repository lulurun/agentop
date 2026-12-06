"""History: the past sessions agentop started, to resume or delete.

A session's registry record keeps the agent tool's own session ID once the
service has seen it (`agent_session_id`). A past session is one whose record
has that ID, is no longer in the session list, and whose transcript the tool
still has and has written to within the history window. Older ones are not
worth reopening, so they are not listed.
"""

from __future__ import annotations

import re
import time

from agentop.core import records as registry
from agentop.core import harness as harnesses

_PID_SUFFIX = re.compile(r"-\d+$")
# The date and time agentop used to add to a resumed session's name.
_RESUMED_AT = re.compile(r"\s+\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


def resolve_agent_ids(records: dict[str, dict], listed: set[str]) -> dict[str, dict]:
    """Agent session IDs for ended sessions that never had one recorded, such as a
    Codex session closed while the service was down, from the tool's own records.
    Returns the fields to add, by registry name.
    """
    updates = {}
    for name, record in records.items():
        if name in listed or record.get("agent_session_id") or not record.get("managed"):
            continue
        pid, started = record.get("agent_pid"), record.get("agent_started")
        agent = harnesses.get(record.get("tool") or "")
        if agent is None or not pid or not started:
            continue
        try:
            found = agent.session_id_after(pid, started)
        except Exception:
            found = None
        if found:
            updates[name] = {"agent_session_id": found}
    return updates


def last_active(tool: str, agent_session_id: str) -> float | None:
    """When the tool last wrote the session's transcript, or None when it has none."""
    agent = harnesses.get(tool)
    if agent is None:
        return None
    try:
        _base, found = agent.transcript_files(agent_session_id)
        times = [f.stat().st_mtime for f in found if f.is_file()]
    except OSError:
        return None
    return max(times) if times else None


def base_name(name: str, record: dict) -> str:
    """The session's name without the date a resume added: `fix-auth 2026-11-01 10:00` is `fix-auth`."""
    display = record.get("display_name") or _PID_SUFFIX.sub("", name)
    return _RESUMED_AT.sub("", display).strip() or display


def list_history(
    records: dict[str, dict],
    listed: set[str],
    live_agent_ids: set[str],
    window_seconds: float,
    now: float | None = None,
) -> list[dict]:
    """Past sessions agentop started, used within the window, newest first.

    `listed` are the registry names still in the session list, and
    `live_agent_ids` the agent session IDs running now: neither is history,
    nor is an agent session one of the listed sessions resumed.
    A session resumed more than once has several records; it is listed once.
    """
    now = time.time() if now is None else now
    in_use = set(live_agent_ids) | {records[n].get("agent_session_id") for n in listed if n in records}
    found: dict[tuple[str, str], dict] = {}
    for name, record in records.items():
        tool, agent_id = record.get("tool"), record.get("agent_session_id")
        if not (record.get("managed") and tool and agent_id) or record.get("readonly"):
            continue
        if name in listed or agent_id in in_use:
            continue
        key = (tool, agent_id)
        previous = found.get(key)
        if previous and (previous["created_at"] or 0) >= (record.get("created_at") or 0):
            continue
        found[key] = {
            "id": name,
            "project": record.get("project") or "default",
            "tool": tool,
            "session_id": agent_id,
            "name": base_name(name, record),
            "title": record.get("ai_title"),
            "description": record.get("description") or "",
            "cwd": record.get("work_dir") or "",
            "created_at": record.get("created_at"),
            "ended_at": record.get("ended_at"),
        }
    items = []
    for item in found.values():
        updated = last_active(item["tool"], item["session_id"])
        if updated is None or now - updated > window_seconds:
            continue
        item["last_active"] = updated
        items.append(item)
    items.sort(key=lambda i: i["last_active"], reverse=True)
    return items


def record(name: str) -> dict | None:
    """A past session's registry record, by name, as the fields a session's files are found by. None if it isn't one."""
    found = registry.load()["sessions"].get(name)
    if not found or not (found.get("managed") and found.get("tool") and found.get("agent_session_id")) or found.get("readonly"):
        return None
    return {"id": name, "tool": found["tool"], "session_id": found["agent_session_id"], "cwd": found.get("work_dir") or ""}


def past_sessions(rows: list[dict], window_seconds: float) -> list[dict]:
    """History's items, given the store's live rows. Agent IDs found on the way are saved, so each is looked up once."""
    records = registry.load()["sessions"]
    listed = {row["id"] for row in rows}
    for name, fields in resolve_agent_ids(records, listed).items():
        registry.upsert_session(name, fields)
        records[name] = {**records[name], **fields}
    return list_history(records, listed, {row["session_id"] for row in rows if row.get("session_id")}, window_seconds)
