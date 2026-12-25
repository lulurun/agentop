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
from collections.abc import Callable
from pathlib import Path

from agentop.core import harness as harnesses
from agentop.core import records as registry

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
    except OSError:
        return None
    return _newest(found)


def _newest(files: list[Path]) -> float | None:
    try:
        times = [f.stat().st_mtime for f in files if f.is_file()]
    except OSError:
        return None
    return max(times) if times else None


def _last_actives(items: list[dict]) -> list[float | None]:
    """`last_active` of each item, a tool's sessions all looked up together where it can."""
    wanted: dict[str, list[str]] = {}
    for item in items:
        wanted.setdefault(item["tool"], []).append(item["session_id"])
    found: dict[str, dict[str, list[Path]] | None] = {}
    for tool, ids in wanted.items():
        agent = harnesses.get(tool)
        try:
            found[tool] = agent.find_transcripts(ids) if agent else None
        except OSError:
            found[tool] = None
    return [last_active(tool, sid) if found[tool] is None else _newest(found[tool].get(sid, []))
            for tool, sid in ((item["tool"], item["session_id"]) for item in items)]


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
    *,
    wanted: Callable[[str, str, str, str], bool] | None = None,
    limit: int | None = None,
    query: str = "",
    after: tuple[float, str] | None = None,
) -> list[dict]:
    """Past sessions agentop started, used within the window, newest first (equal times, by id).

    `listed` are the registry names still in the session list, and
    `live_agent_ids` the agent session IDs running now: neither is history,
    nor is an agent session one of the listed sessions resumed.
    A session resumed more than once has several records; it is listed once.
    `wanted(id, project, name, tool)` picks among those, before any transcript is looked for.
    `query` keeps those whose record holds every word of it; `after` is the (last_active, id) of the last one
    already seen, and only the ones after it are listed. Neither reads a transcript beyond what listing needs.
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
            "model": record.get("model"),
        }
    terms = query.casefold().split()
    chosen = [i for i in found.values() if (wanted is None or wanted(i["id"], i["project"], i["name"], i["tool"]))
              and all(t in _haystack(i) for t in terms)]
    items = []
    for item, updated in zip(chosen, _last_actives(chosen)):
        if updated is None or now - updated > window_seconds:
            continue
        item["last_active"] = updated
        items.append(item)
    items.sort(key=lambda i: (-i["last_active"], i["id"]))
    if after is not None:
        items = [i for i in items if (-i["last_active"], i["id"]) > (-after[0], after[1])]
    return items if limit is None else items[:limit]


def _haystack(item: dict) -> str:
    fields = (item["id"], item["name"], item["title"], item["description"], item["cwd"], item["tool"], item["model"],
              item["session_id"])
    return "\n".join(f.casefold() for f in fields if f)


def record(name: str) -> dict | None:
    """A past session's registry record, by name, as the fields a session's files are found by. None if it isn't one."""
    found = registry.load()["sessions"].get(name)
    if not found or not (found.get("managed") and found.get("tool") and found.get("agent_session_id")) or found.get("readonly"):
        return None
    return {"id": name, "tool": found["tool"], "session_id": found["agent_session_id"], "cwd": found.get("work_dir") or ""}


def past_names(ids: list[str]) -> list[dict]:
    """The name and folder of each ended session among `ids`, from its record alone."""
    records = registry.load()["sessions"]
    return [{"id": i, "name": base_name(i, records[i]), "cwd": records[i].get("work_dir") or ""}
            for i in ids if i in records and records[i].get("managed") and not records[i].get("readonly")]


def past_sessions(
    rows: list[dict],
    window_seconds: float,
    *,
    wanted: Callable[[str, str, str, str], bool] | None = None,
    limit: int | None = None,
    query: str = "",
    after: tuple[float, str] | None = None,
) -> list[dict]:
    """History's items, given the store's live rows. Agent IDs found on the way are saved, so each is looked up once.

    `wanted` also limits whose missing agent IDs are looked up (`list_history`).
    """
    records = registry.load()["sessions"]
    listed = {row["id"] for row in rows}
    scope = records if wanted is None else {
        name: r for name, r in records.items()
        if wanted(name, r.get("project") or "default", base_name(name, r), r.get("tool") or "")
    }
    for name, fields in resolve_agent_ids(scope, listed).items():
        registry.upsert_session(name, fields)
        records[name] = {**records[name], **fields}
    live = {row["session_id"] for row in rows if row.get("session_id")}
    return list_history(records, listed, live, window_seconds, wanted=wanted, limit=limit, query=query, after=after)
