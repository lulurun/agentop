"""Read-only Progress Viewer data from Relay records and track documents."""

from __future__ import annotations

import json
import re
from pathlib import Path

from agentop.core import Projects

from . import journal, quotes, records, results, schema, track
from .role_instructions import DISCUSSION

MAX_DOC_BYTES = 1_000_000
MAX_STATE_BYTES = 64_000_000
_N = r"\d{1,9}"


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


def _closed_key(row: dict):
    return (row["closed_at"] is None, -(row["closed_at"] or 0), row["id"])


def _open_key(row: dict):
    return (row["opened_at"] is None, -(row["opened_at"] or 0), row["id"])


def generations(reader: _Reader, project: str) -> list[int]:
    """The directions written under track/: a folder holding only its discussion is not one yet."""
    folder = track.root(project)
    if reader.inside(folder) is None or not folder.is_dir():
        return []
    return sorted((int(p.name) for p in folder.iterdir()
                   if re.fullmatch(_N, p.name) and int(p.name) > 0 and p.is_dir() and reader.inside(p) is not None
                   and any(f.name != DISCUSSION for f in p.iterdir())),
                  reverse=True)


def _snapshot(reader: _Reader, project: str, wanted: int | None):
    """One committed revision of the state, and the directions it has.

    Needs no lock: relay.json is replaced whole, and the schema-3 records of a published revision never change."""
    path = Projects.meta_dir(project) / 'relay.json'
    raw = reader.text(path, MAX_STATE_BYTES, metadata=True)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    if isinstance(data, dict):
        if data.get('schema_version') == journal.SCHEMA and 'storage_generation' in data:
            data, *shown = journal.read_progress(path, data, generations(reader, project), wanted)
            schema.check_schema(data)
            schema.check_optional_fields(data)
            return data, *shown
        schema.check_schema(data)
        schema.check_optional_fields(data)
    if not isinstance(data, dict) or not isinstance(data.get('plans'), dict) or not data['plans']:
        return schema.fresh(), [], None, None
    try:
        return data, *journal.directions(data['plans'], data.get('current_plan'), generations(reader, project), wanted)
    except (ValueError, TypeError):
        reader.issues.append('relay.json has unreadable records; skipped')
        return schema.fresh(), [], None, None


def read(project: str, wanted: int | None = None) -> dict:
    """The progress of one direction, the current one by default; a direction that isn't there falls back to it."""
    reader = _Reader(project)
    data, found, current, n = _snapshot(reader, project, wanted)
    if f'P{n}' in data['plans']:
        try:
            return _current(project, data, n, found, wanted, reader, current)
        except (ValueError, KeyError, TypeError, AttributeError):
            reader.issues.append('relay.json has unreadable records; skipped')
    result = _read(project, wanted)
    result['issues'].extend(reader.issues)
    if current is not None:
        result.update(current=current, generations=found)
    return result


def _current(project, data, n, found, wanted, reader, current):
    p = data['plans'][f'P{n}']
    folder = track.gen_dir(project, n)
    # Rendered after the state is saved, so each may be of a neighbouring revision; read before the slower scan.
    direction = reader.text(folder / 'DIRECTION.md')
    plan_text = reader.text(folder / 'PLAN.md')
    rows = []
    for w in data['workers'].values():
        if w['plan'] != p['id'] or not w['action']:
            continue
        try:
            reported = bool(w['rounds'][-1].get('reported_at'))
            rows.append({**quotes.record(w), 'generation': n, 'unlinked': False,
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
                   for a in records.actions(p).values()]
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
    if not found:
        return result

    folder = track.gen_dir(project, n)
    direction = reader.text(folder / "DIRECTION.md")
    plan = reader.text(folder / "PLAN.md")
    result.update(direction=direction, plan=plan)
    result["missing"].update(direction=direction is None, plan=plan is None)
    result["direction_placeholder"] = direction is not None and _placeholder(direction)

    result.update(results.by_action(project, n, plan, []))
    return result
