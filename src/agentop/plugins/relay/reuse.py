"""Reuse of decoded Relay state, kept as compressed pickles under the content it was decoded from.

A reader always gets objects of its own, and on any doubt the state is read and decoded again.
"""

import hashlib
import io
import json
import logging
import os
import pickle
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import zstandard

from agentop import paths

from . import journal, snapshot

LOG = logging.getLogger(__name__)
OFF = 'relay-reuse.off'
MAX_PROJECTS = 16
MAX_BYTES = 32 << 20
UNUSED_SECONDS = 600
# When there is no room, one in use stays: passes go round the projects, so the oldest is always the next needed.
BUSY_SECONDS = 60
# Uses after which the state is decoded again and compared with what was kept: 10 minutes of passes.
CHECK_EVERY = 300


@dataclass
class Entry:
    digest: bytes
    size: int
    database: Path | None
    storage: tuple | None
    pointer: tuple | None
    packed: bytes | None = None
    refused_at: float | None = None
    uses: int = 0
    used_at: float = field(default_factory=time.monotonic)


# Both stream: freed buffers as large as a state stay in the process, 50 MB of them for four projects.
def pack(value) -> bytes:
    packed = io.BytesIO()
    with zstandard.ZstdCompressor(level=1).stream_writer(packed, closefd=False) as stream:
        pickle.dump(value, stream, pickle.HIGHEST_PROTOCOL)
    return packed.getvalue()


def unpack(packed: bytes):
    return pickle.load(io.BufferedReader(zstandard.ZstdDecompressor().stream_reader(packed), 1 << 17))


class Cache:
    """What one process keeps. It does nothing until started: a command decodes once and ends."""

    def __init__(self):
        self.on = False
        self.differed = None
        self._entries: dict[str, Entry] = {}
        self._lock = threading.Lock()
        self._counts, self._fallbacks = Counter(), Counter()

    def stop(self):
        self.on = False
        self.clear()

    def clear(self):
        with self._lock:
            self._entries.clear()

    def active(self) -> bool:
        if not self.on or self.differed:
            return False
        if (paths.state_dir() / OFF).exists():
            self.clear()
            return False
        return True

    def forget(self, path):
        with self._lock:
            self._entries.pop(str(path), None)

    def keep_only(self, found):
        """Drop the projects whose state isn't at one of `found`, and those unused for long."""
        found, now = {str(path) for path in found}, time.monotonic()
        with self._lock:
            self._entries = {key: e for key, e in self._entries.items()
                             if key in found and now - e.used_at <= UNUSED_SECONDS}

    def report(self) -> dict:
        active = self.active()
        with self._lock:
            kept = [e for e in self._entries.values() if e.packed]
            return {'active': active, 'differed': self.differed, 'hits': self._counts['hits'],
                    'misses': self._counts['misses'], 'checks': self._counts['checks'],
                    'fallbacks': dict(self._fallbacks), 'projects': len(kept), 'bytes': sum(len(e.packed) for e in kept),
                    'max_projects': MAX_PROJECTS, 'max_bytes': MAX_BYTES}

    # ------------------------------------------------------------------ reading

    def read(self, path, file, decode, *, locked):
        """The state the open `file` names, and the private copy that goes with it or None. `decode` reads it afresh.

        Only a reader with the project lock changes what is kept.
        """
        if not self.active():
            return decode(json.loads(file.read().decode())), None
        with self._lock:
            entry = self._entries.get(str(path))
        if entry and (os.fstat(file.fileno()).st_size != entry.size
                      or hashlib.file_digest(file, 'sha256').digest() != entry.digest):
            entry = None
        found, check = None, False
        if entry and entry.packed:
            entry.used_at = time.monotonic()
            found = self._take(path, entry)
            check = found and locked and entry.uses >= CHECK_EVERY
            if found and not check:
                entry.uses += 1
                self._counts['hits'] += 1
                return found
        if not check:
            self._counts['misses'] += 1
        file.seek(0)
        payload = file.read()
        # Of the very bytes decoded, whatever was hashed above.
        digest, size = hashlib.sha256(payload).digest(), len(payload)
        if entry and entry.digest != digest:
            entry = found = None
            check = False
        raw = json.loads(payload.decode())
        del payload
        database = journal.database(path, raw)
        before = database and journal.storage_stamp(database)
        data = decode(raw)
        if not locked:
            return data, None
        if check:
            self._counts['checks'] += 1
            if json.dumps(data) != json.dumps(found[0]):
                self.differed = str(path)
                self.clear()
                LOG.error('Relay state kept for %s differs from what is stored; it is decoded on every read from now on', path)
                return data, None
        try:
            return data, self._keep(path, (digest, size), entry, data, database, before)
        except Exception:
            LOG.exception('Cannot keep the Relay state of %s', path)
            self._doubt(path, 'error')
            return data, None

    def _take(self, path, entry):
        try:
            if entry.database and journal.storage_stamp(entry.database) != entry.storage:
                return self._doubt(path, 'storage')
            data, copy = unpack(entry.packed)
            return (journal.State(data, entry.pointer, None, entry.storage) if entry.database else data), copy
        except Exception:
            LOG.exception('Cannot reuse the Relay state of %s', path)
            return self._doubt(path, 'error')

    def _doubt(self, path, why):
        self._fallbacks[why] += 1
        self.forget(path)

    def _keep(self, path, name, entry, data, database, before):
        """Note the state, and on the second read of the same one keep it: one that changes on every pass costs no more."""
        if data.get('run_state') == 'closed':
            self.forget(path)
            return None
        if database and before != journal.storage_stamp(database):
            return self._doubt(path, 'storage')
        if database and not (before and journal.settled(before)):
            return self._doubt(path, 'unsettled')
        now, copy = time.monotonic(), None
        again = entry and entry.storage == before
        refused_at = entry.refused_at if again else None
        entry = Entry(*name, database, before, data.pointer if database else None, refused_at=refused_at)
        if again and (refused_at is None or now - refused_at > UNUSED_SECONDS):
            copy = snapshot.copy(dict(data))
            entry.packed = pack((dict(data), copy))
        with self._lock:
            self._entries.pop(str(path), None)
            if not self._room(len(entry.packed or b'')):
                self._fallbacks['full'] += 1
                entry.packed, entry.refused_at = None, now
            if self._fits(0):
                self._entries[str(path)] = entry
        return copy

    def _room(self, size):
        now = time.monotonic()
        for key, e in sorted(self._entries.items(), key=lambda item: item[1].used_at):
            if self._fits(size):
                break
            if now - e.used_at > BUSY_SECONDS:
                del self._entries[key]
        return self._fits(size)

    def _fits(self, size):
        return (len(self._entries) < MAX_PROJECTS
                and sum(len(e.packed or b'') for e in self._entries.values()) + size <= MAX_BYTES)


CACHE = Cache()
