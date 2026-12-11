"""Agentop's own copy of the agent tools' transcripts. See docs/0_12_03_memory.md.

A sweep brings the archive up to date with the tools' files. A grown file costs only its new
bytes. Nothing is ever deleted: a removed file stays, and a rewritten one keeps its old copy.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from agentop import harnesses
from agentop.jsonfile import move_aside, write_json_atomic

SAMPLE_BYTES = 4096
MAX_ERRORS = 20


@dataclass(frozen=True)
class Source:
    tool: str
    root: Path
    files: Callable[[Path], Iterator[Path]]


def default_sources() -> list[Source]:
    """Each tool's transcripts root, and which of its files to keep: the tool's own module says."""
    return [Source(a.name, root, a.archive_files) for a in harnesses.AGENTS if (root := a.transcripts_root())]


def _read_at(path: Path, offset: int, size: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(size)


def _still_prefix(source: Path, copy: Path, length: int, whole: bool) -> bool:
    """Whether the copy's bytes are still the start of the source: all of them, or a sample at each end."""
    if whole:
        step = 1024 * 1024
        return all(
            _read_at(source, at, min(step, length - at)) == _read_at(copy, at, min(step, length - at))
            for at in range(0, length, step)
        )
    head = min(SAMPLE_BYTES, length)
    tail_at = max(0, length - SAMPLE_BYTES)
    return _read_at(source, 0, head) == _read_at(copy, 0, head) and _read_at(source, tail_at, length - tail_at) == _read_at(
        copy, tail_at, length - tail_at
    )


def _old_name(copy: Path) -> Path:
    """An unused `<name>.<timestamp>` for the copy being replaced."""
    stamp = int(time.time())
    while (old := copy.with_name(f"{copy.name}.{stamp}")).exists():
        stamp += 1
    return old


def _append(source: Path, copy: Path, offset: int) -> int:
    """Append the source's bytes from offset on. Returns the copy's new size."""
    size = offset
    with open(source, "rb") as src, open(copy, "ab") as dst:
        src.seek(offset)
        while chunk := src.read(1024 * 1024):
            dst.write(chunk)
            size += len(chunk)
    return size


def _copy(source: Path, copy: Path) -> int:
    copy.parent.mkdir(parents=True, exist_ok=True)
    tmp = copy.with_name(copy.name + ".partial")
    shutil.copyfile(source, tmp)
    os.replace(tmp, copy)
    return copy.stat().st_size


class Archive:
    def __init__(self, folder: Path, sources: list[Source] | None = None):
        self.folder = folder
        self.files_dir = folder / "archive"
        self.state_path = folder / "state.json"
        self.sources = sources if sources is not None else default_sources()
        self.state: dict = self._load()

    def _load(self) -> dict:
        """The saved state. One that isn't valid is moved aside, not saved over; one that can't be read (OSError) raises."""
        try:
            state = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            state = None
        except ValueError:
            state = {}
        if state is None:
            return {"files": {}, "last_sweep": None}
        if isinstance(state, dict) and isinstance(state.get("files"), dict):
            return state
        move_aside(self.state_path, "isn't a valid archive state")
        return {"files": {}, "last_sweep": None}

    def _save(self) -> None:
        write_json_atomic(self.state_path, self.state, indent=None)

    def sweep(self, stop: Callable[[], bool] = lambda: False) -> dict:
        """Bring the archive up to date. Returns what this sweep did. `stop` ends it early; the next sweep carries on."""
        started = time.time()
        counts = {"copied": 0, "appended": 0, "replaced": 0, "unchanged": 0}
        errors: list[str] = []
        files = self.state["files"]
        for source in self.sources:
            if not source.root.is_dir():
                continue
            for path in source.files(source.root):
                if stop():
                    break
                key = f"{source.tool}/{path.relative_to(source.root)}"
                try:
                    counts[self._bring(key, path, files)] += 1
                except OSError as exc:
                    if len(errors) < MAX_ERRORS:
                        errors.append(f"{key}: {exc}")
        self.state["last_sweep"] = {
            "at": started,
            "seconds": round(time.time() - started, 3),
            **counts,
            "errors": errors,
        }
        self._save()
        return self.state["last_sweep"]

    def _bring(self, key: str, path: Path, files: dict) -> str:
        stat = path.stat()
        known = files.get(key)
        # A write can put the size and the modification time back, but not the change time or the file's number.
        seen = {"mtime": stat.st_mtime, "ino": stat.st_ino, "ctime": stat.st_ctime_ns}
        if known and known["size"] == stat.st_size and all(known.get(k, v) == v for k, v in seen.items()):
            known.update(seen)
            return "unchanged"
        copy = self.files_dir / key
        result = "copied"
        if copy.exists():
            have = copy.stat().st_size
            # Tools append in place. A file that didn't grow, or is a new one, may differ anywhere.
            whole = stat.st_size == have or bool(known) and known.get("ino", stat.st_ino) != stat.st_ino
            if stat.st_size >= have and _still_prefix(path, copy, have, whole):
                size = _append(path, copy, have) if stat.st_size > have else have
                files[key] = {"size": size, **seen}
                return "appended" if size > have else "unchanged"
            # Rewritten or shrunk: keep what was there, then take the new file.
            os.replace(copy, _old_name(copy))
            result = "replaced"
        files[key] = {"size": _copy(path, copy), **seen}
        return result

    def status(self) -> dict:
        files = self.state["files"]
        by_tool: dict[str, dict] = {}
        for key, info in files.items():
            tool = key.split("/", 1)[0]
            entry = by_tool.setdefault(tool, {"files": 0, "bytes": 0})
            entry["files"] += 1
            entry["bytes"] += info["size"]
        return {
            "folder": str(self.files_dir),
            "files": len(files),
            "bytes": sum(e["bytes"] for e in by_tool.values()),
            "tools": by_tool,
            "last_sweep": self.state.get("last_sweep"),
        }
