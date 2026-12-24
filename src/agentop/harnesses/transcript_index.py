"""Finding many sessions' transcripts at once: each folder is listed once, then again only when it changes."""

from __future__ import annotations

import itertools
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

# A folder can change again within one tick of its timestamp, so a listing this close to it isn't trusted yet.
SETTLE_NS = 3_000_000_000
# Some filesystems don't stamp every change (a network mount, a restored tree): every folder is listed again this often.
RELIST_SECONDS = 600
RELISTS = 8
UNUSED_SECONDS = 3600


class Listing:
    """One folder's names. `version` moves when they change, `relisted` at each routine relisting."""

    __slots__ = ("at", "files", "folders", "links", "path", "relisted", "round", "settled", "stamp", "used", "version")

    def __init__(self, path: str):
        self.path = path
        self.stamp = None
        self.settled = False
        self.files: dict[str, int] = {}
        self.folders: tuple[str, ...] = ()
        self.links: tuple[str, ...] = ()
        self.at = self.used = 0.0
        self.round = self.version = self.relisted = 0


class FolderCache:
    """Folder listings, each checked against its folder at most once per round. For one thread at a time."""

    def __init__(self):
        self._listings: dict[str, Listing] = {}
        self._versions = itertools.count(1)
        self._relists = RELISTS
        self._pruned = time.time()
        self.round = 1

    def __len__(self) -> int:
        return len(self._listings)

    def begin(self) -> None:
        """Start a round: every folder asked for is checked again."""
        self.round += 1
        # Sized so that all of them get their turn well within RELIST_SECONDS.
        self._relists = max(RELISTS, len(self._listings) // 100)
        now = time.time()
        if now - self._pruned >= UNUSED_SECONDS:
            self._pruned = now
            self._listings = {k: v for k, v in self._listings.items() if now - v.used < UNUSED_SECONDS}

    def get(self, path: str) -> Listing | None:
        """The folder's listing, or None where there is no folder."""
        listing = self._listings.get(path)
        if listing is None:
            listing = self._listings[path] = Listing(path)
        if listing.round != self.round:
            self._check(listing)
            listing.round = self.round
        return listing if listing.stamp else None

    def _check(self, listing: Listing) -> None:
        now = listing.used = time.time()
        try:
            stat = os.stat(listing.path)
            stamp = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns)
            routine = False
            if listing.stamp == stamp and listing.settled:
                if now - listing.at < RELIST_SECONDS or self._relists <= 0:
                    return
                self._relists -= 1
                routine = True
            files, folders, links = self._scan(listing.path)
        except OSError:
            if listing.stamp:
                listing.stamp, listing.files, listing.folders, listing.links = None, {}, (), ()
                listing.version = next(self._versions)
            return
        if listing.stamp is None or (files, folders, links) != (listing.files, listing.folders, listing.links):
            listing.files, listing.folders, listing.links = files, folders, links
            listing.version = next(self._versions)
        listing.relisted += routine
        listing.stamp, listing.at = stamp, now
        listing.settled = now * 1e9 - max(stat.st_mtime_ns, stat.st_ctime_ns) > SETTLE_NS

    @staticmethod
    def _scan(path: str) -> tuple[dict[str, int], tuple[str, ...], tuple[str, ...]]:
        files, folders, links = {}, [], []
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.name)
                    elif entry.is_file():
                        files[entry.name] = entry.inode()
                    elif entry.is_symlink() and entry.is_dir():
                        links.append(entry.name)
                except OSError:
                    continue
        return files, tuple(folders), tuple(links)

    def walk(self, path: str) -> Iterator[Listing]:
        """The folder's listing and those of every folder under it, not following links."""
        pending = [path]
        while pending:
            listing = self.get(pending.pop())
            if listing:
                yield listing
                pending += [f"{listing.path}/{name}" for name in listing.folders]


class RolloutTree:
    """Codex's rollout files by name, in its live and archived folders."""

    def __init__(self, folders: FolderCache, root: Path):
        self.folders = folders
        self.root = root
        self.listings: dict[str, Listing] = {}
        self.version = 0
        self._round = 0
        self._versions: dict[str, int] = {}
        self._by_ending: dict[int, dict[str, list[Path]]] = {}

    def refresh(self) -> None:
        if self._round == self.folders.round:
            return
        self.listings = {listing.path: listing for folder in ("sessions", "archived_sessions")
                         for listing in self.folders.walk(f"{self.root}/{folder}")}
        versions = {path: listing.version for path, listing in self.listings.items()}
        if versions != self._versions:
            self._versions = versions
            self._by_ending = {}
            self.version += 1
        self._round = self.folders.round

    def named(self, thread: str) -> list[Path]:
        """The files `rollout-*{thread}.jsonl*`, sorted."""
        self.refresh()
        size = len(thread)
        if size not in self._by_ending:
            endings: dict[str, list[Path]] = {}
            for listing in self.listings.values():
                for name in listing.files:
                    stem, found, _ = name.partition(".jsonl")
                    if found and name.startswith("rollout-") and len(stem) >= size + len("rollout-"):
                        endings.setdefault(stem[-size:], []).append(Path(listing.path, name))
            self._by_ending[size] = {ending: sorted(paths) for ending, paths in endings.items()}
        return self._by_ending[size].get(thread, [])


class CodexIndex:
    """Threads' rollouts: where Codex's database says, else by name, as `CodexHarness.transcript_files` looks."""

    def __init__(self, folders: FolderCache, root: Path, home: Path, recorded: Callable[[Iterable[str]], dict[str, str]]):
        self.tree = RolloutTree(folders, root)
        self.home = home
        self._recorded = recorded

    def version(self) -> int:
        self.tree.refresh()
        return self.tree.version

    def candidates(self, thread: str) -> tuple:
        """What the listings alone say of a thread; a change means it is worth finding again."""
        return tuple(self.tree.named(thread))

    def find(self, threads: Iterable[str]) -> dict[str, list[Path]]:
        threads = list(threads)
        recorded = self._recorded(threads)
        found = {}
        for thread in threads:
            if thread in recorded:
                path = Path(recorded[thread])
                if path.is_relative_to(self.home):
                    path = self.tree.root / path.relative_to(self.home)
                if path.is_file():
                    found[thread] = [path]
                    continue
            if paths := self.tree.named(thread):
                found[thread] = paths
        return found


class ClaudeIndex:
    """Conversations' logs, and the files in the folder of the same name beside each."""

    def __init__(self, folders: FolderCache, root: Path):
        self.folders = folders
        self.root = str(root)
        self._round = self._version = 0
        self._versions: dict[str, int] = {}
        self._logs: dict[str, tuple[str, bool]] = {}

    def _refresh(self) -> None:
        if self._round == self.folders.round:
            return
        top = self.folders.get(self.root)
        projects = [listing for name in (*top.folders, *top.links)
                    if (listing := self.folders.get(f"{self.root}/{name}"))] if top else []
        versions = {listing.path: listing.version for listing in projects}
        if versions != self._versions:
            logs: dict[str, tuple[str, bool]] = {}
            for listing in projects:
                beside = {*listing.folders, *listing.links}
                for name in listing.files:
                    if name.endswith(".jsonl"):
                        thread = name.removesuffix(".jsonl")
                        logs.setdefault(thread, (listing.path, thread in beside))
            self._versions, self._logs = versions, logs
            self._version += 1
        self._round = self.folders.round

    def version(self) -> int:
        self._refresh()
        return self._version

    def candidates(self, thread: str) -> tuple:
        self._refresh()
        return self._logs.get(thread, ())

    def find(self, threads: Iterable[str]) -> dict[str, list[Path]]:
        self._refresh()
        found = {}
        for thread in threads:
            if thread not in self._logs:
                continue
            folder, beside = self._logs[thread]
            extra = sorted(Path(listing.path, name) for listing in self.folders.walk(f"{folder}/{thread}")
                           for name in listing.files) if beside else []
            found[thread] = [Path(folder, f"{thread}.jsonl"), *extra]
        return found


class Lookup:
    """One tool's index with its folder listings, kept between calls from any thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._key: object = None
        self._folders = FolderCache()
        self._index = None

    def find(self, key: object, make: Callable[[FolderCache], object], threads: Iterable[str]) -> dict[str, list[Path]]:
        """`make(folders)`'s index of `threads`; a changed `key` starts over."""
        with self._lock:
            if self._index is None or key != self._key:
                self._folders = FolderCache()
                self._index, self._key = make(self._folders), key
            self._folders.begin()
            return self._index.find(threads)
