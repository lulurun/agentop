"""What Relay's passes share: transcript discovery, live sessions, and how far each project's history was checked."""

import heapq
import io
import json
import os
import random
import time
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from zstandard import ZstdDecompressor, ZstdError

from agentop.core import OpsError, Sessions
from agentop.harnesses import session_files

from . import meter

# How old the shared snapshot (sessions, folder listings) may be when a project's pass starts to use it.
SNAPSHOT_SECONDS = 5
# Historical sources checked, and bytes of them read, per sweep over all projects; each project gets at least the minimum.
HISTORY_SOURCES, HISTORY_SOURCES_MIN = 128, 4
HISTORY_BYTES, HISTORY_BYTES_MIN = 32 << 20, 1 << 20
# Rollout headers read per sweep when no budget needs all of them at once.
HEADERS = 1024
HEADER_BYTES = 1 << 20
HEADER_RECHECKS = 64
# A rollout still without a whole first line after this long is taken as damaged.
HEADER_WAIT_SECONDS = 3600


def read_header(path):
    """A rollout's (thread, metadata) or None, and whether that is final: False if not fully written yet, None if unreadable."""
    try:
        with open(path, 'rb') as file:
            if session_files.transcript_compressed(Path(path)):
                line = io.BufferedReader(ZstdDecompressor().stream_reader(file)).readline(HEADER_BYTES)
            else:
                line = file.readline(HEADER_BYTES)
    except OSError:
        return None, None
    except ZstdError:
        return None, False
    try:
        first = json.loads(line)
    except ValueError:
        return None, line.endswith(b'\n') or len(line) == HEADER_BYTES
    return meter.codex_meta(first) if isinstance(first, dict) else None, True


def rotation(items, cursor):
    """Sorted `items` from the one after `cursor` round to it."""
    start = bisect_right(items, cursor)
    return items[start:] + items[:start]


class Headers:
    """Each rollout's first record, read once per file, and the threads they say were spawned by others."""

    def __init__(self, tree: session_files.RolloutTree):
        self.tree = tree
        self.version = 0
        self._round = 0
        self._synced: dict[str, tuple] = {}
        self._known: dict[str, tuple] = {}
        self._unread: dict[str, int] = {}
        self._partial: dict[str, tuple] = {}
        self._recheck: dict[str, int] = {}
        self._by_parent: dict[str, list[str]] | None = None
        self._records: dict[str, list[tuple]] = {}

    def refresh(self, every: bool) -> None:
        """Follow the folders' changes and read new headers: `every` one, or a sweep's share, newest first."""
        self.tree.refresh()
        first = self._round != self.tree.folders.round
        if first:
            self._sync()
        if not (first or every):
            return
        for path, (inode, stamp) in list(self._partial.items()) if first else ():
            if stamp is None or self._stamp(path) != stamp or time.time() - stamp[1] / 1e9 >= HEADER_WAIT_SECONDS:
                self._read(path, inode)
        chosen = list(self._unread) if every else heapq.nlargest(HEADERS, self._unread, key=os.path.basename)
        for path in chosen:
            self._read(path, self._unread.pop(path))
        if first:
            for path in list(self._recheck)[:max(HEADER_RECHECKS, len(self._known) // 100)]:
                self._read(path, self._recheck.pop(path))
        self._round = self.tree.folders.round

    def _sync(self):
        for folder in self._synced.keys() - self.tree.listings.keys():
            for name in self._synced.pop(folder)[2]:
                self._forget(f'{folder}/{name}')
        for folder, listing in self.tree.listings.items():
            version, relisted, before = self._synced.get(folder, (None, listing.relisted, {}))
            if version != listing.version:
                files = {name: inode for name, inode in listing.files.items()
                         if name.startswith('rollout-') and name.endswith(('.jsonl', '.jsonl.zst'))}
                for name in before.keys() - files.keys():
                    self._forget(f'{folder}/{name}')
                for name, inode in files.items():
                    if before.get(name) != inode:
                        self._forget(f'{folder}/{name}')
                        self._unread[f'{folder}/{name}'] = inode
            else:
                files = before
            if relisted != listing.relisted:
                self._recheck.update((path, inode) for name, inode in files.items()
                                     if (path := f'{folder}/{name}') in self._known)
            self._synced[folder] = listing.version, listing.relisted, files

    def _forget(self, path):
        for paths in (self._unread, self._partial, self._recheck):
            paths.pop(path, None)
        if self._known.pop(path, (None, None))[1]:
            self._changed()

    def _changed(self):
        self.version += 1
        self._by_parent = None

    @staticmethod
    def _stamp(path):
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def _read(self, path, inode):
        stamp = self._stamp(path)
        parsed, final = read_header(path)
        if stamp is None:
            # Gone since it was listed: the next listing drops it, or finds it again.
            return
        if final is None:
            # Nothing was learned, whatever the file's age: try again next round.
            self._partial[path] = inode, None
            return
        if not final and time.time() - stamp[1] / 1e9 < HEADER_WAIT_SECONDS:
            self._partial[path] = inode, stamp
            return
        self._partial.pop(path, None)
        before = self._known.get(path, (None, None))[1]
        self._known[path] = inode, parsed
        if before != parsed:
            self._changed()

    def get(self, path: Path):
        """The file's (thread, metadata), or None."""
        known = self._known.get(str(path))
        return known[1] if known else read_header(path)[0]

    def descendants(self, roots: Iterable[str], seen: set[str] | None = None) -> Iterator[tuple]:
        """(thread, path, metadata) of each thread spawned under `roots`, parents first; no path if two files claim it."""
        if self._by_parent is None:
            self._records, self._by_parent = {}, {}
            for path in sorted(path for path, (_, parsed) in self._known.items() if parsed):
                thread, meta = self._known[path][1]
                if isinstance(thread, str) and meta.get('parent'):
                    self._records.setdefault(thread, []).append((Path(path), meta))
                    self._by_parent.setdefault(meta['parent'], []).append(thread)
        pending = list(roots)
        seen = set(pending) if seen is None else seen
        for parent in pending:
            for thread in self._by_parent.get(parent, ()):
                if thread in seen:
                    continue
                seen.add(thread)
                records = self._records[thread]
                if len(records) == 1:
                    pending.append(thread)
                    yield thread, *records[0]
                else:
                    yield thread, None, records[0][1]


class Progress:
    """How far one project's history was checked by this process; losing it only costs checking again."""

    def __init__(self):
        self.cursor = None
        self.receipts_cursor = None
        # Sources and messages whose last check read a file which hasn't changed since.
        self.read = {}
        self.receipts = {}
        # What each generated document was last built from, and the file it left.
        self.rendered = {}
        self.signatures = {}
        self.versions = {}
        self.due = {}
        self.last_live = {}
        self.settled = None
        # health.Memory, once something was looked at.
        self.health = None
        # recovery.Memory, likewise.
        self.recovery = None

    def after(self, items, name):
        """All of sorted `items`, from where the last pass stopped."""
        cursor = getattr(self, name)
        # Restarts that keep interrupting a rotation must not always favor the same sources.
        return rotation(items, random.choice(items) if cursor is None else cursor) if items else []


class Discovery:
    """What outlives a sweep. Each service loop, helper or command has its own, used by one thread at a time."""

    def __init__(self):
        self.files = session_files.TranscriptFinder()
        self._headers: dict[Path, Headers] = {}
        self._progress: dict[str, Progress] = {}

    def headers(self, root: Path) -> Headers:
        tree = self.files.rollouts(root)
        if root not in self._headers or self._headers[root].tree is not tree:
            self._headers = {root: Headers(tree)}
        return self._headers[root]

    def progress(self, project: str) -> Progress:
        return self._progress.setdefault(project, Progress())

    def keep(self, projects: Iterable[str]) -> None:
        """Forget projects which are gone."""
        projects = set(projects)
        self._progress = {name: progress for name, progress in self._progress.items() if name in projects}


class Sweep:
    """One round over the projects: a shared snapshot, and each project's share of the historical work.

    `complete` makes every pass check every source instead, as a command that reports or decides needs.
    """

    def __init__(self, registry: Callable[[], dict], tmux: Callable[[], dict | None],
                 discovery: Discovery | None = None, *, projects: int = 1, complete: bool = False):
        self.discovery = discovery or Discovery()
        self.complete = complete
        self.sources = max(HISTORY_SOURCES_MIN, HISTORY_SOURCES // max(projects, 1))
        self.bytes = max(HISTORY_BYTES_MIN, HISTORY_BYTES // max(projects, 1))
        self._registry, self._tmux = registry, tmux
        self.renew()

    def renew(self) -> None:
        """Take the snapshot again."""
        taken = time.monotonic()
        self.sessions, self.live = self._registry(), self._tmux()
        self._running = None
        self._conversations = {}
        self.discovery.files.begin()
        self.taken = taken

    def fresh(self) -> None:
        if time.monotonic() - self.taken > SNAPSHOT_SECONDS:
            self.renew()

    def session(self, sid):
        """The running session, from one scan shared by the sweep, or None."""
        if self._running is None:
            try:
                self._running = {s.id: s for s in Sessions.list()}
            except (OpsError, OSError):
                self._running = {}
        return self._running.get(sid)

    def conversation(self, sid):
        if sid not in self._conversations:
            session = self.session(sid)
            self._conversations[sid] = session.conversation_id if session else None
        return self._conversations[sid]
