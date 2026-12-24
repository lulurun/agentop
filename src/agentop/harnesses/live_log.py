"""Live transcripts read incrementally: a read parses only what was appended since the last one.

A file that did not simply grow is read again from its start (docs/0_02_core.md 8.5).
"""

from __future__ import annotations

import copy
import json
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Protocol

from agentop.core.conversation import compressed, json_lines

# Bytes of the read part compared before what follows them is trusted: its start and its end.
WINDOW = 4096
MAX_LOGS = 64
_ATTEMPTS = 3


class Summary(Protocol):
    def add(self, record: dict) -> None:
        """Count a record for good."""

    def result(self, pending: list[dict]):
        """The answer with `pending` counted too, without keeping them."""


def records_in(data: bytes) -> Iterator[dict]:
    """The JSON objects in lines of JSONL, split and filtered as conversation.json_lines does."""
    for line in data.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


class _Log:
    """What one reading of a file left: how far it got, what it saw there, and the summary so far."""

    def __init__(self):
        self.lock = threading.Lock()
        self.forget()

    def forget(self) -> None:
        self.source: tuple | None = None  # (path, device, inode)
        self.stamp: tuple | None = None  # (size, mtime, ctime) of the content in `value`
        self.offset = 0  # end of the last finished line counted in `summary`
        self.head = self.tail = b""
        self.summary: Summary | None = None
        self.value = None

    def read(self, path: Path, summary: Callable[[], Summary]):
        try:
            with open(path, "rb") as file:
                for attempt in range(_ATTEMPTS):
                    before = os.fstat(file.fileno())
                    source = (str(path), before.st_dev, before.st_ino)
                    stamp = (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    if self.source == source and self.stamp == stamp:
                        return self.value
                    if compressed(path):
                        return self._whole(path, file, source, stamp, summary())
                    if not self._grown(file, source, stamp):
                        self.forget()
                        self.summary = summary()
                    file.seek(self.offset)
                    wanted = before.st_size - self.offset
                    data = file.read(wanted)
                    if len(data) == wanted or attempt == _ATTEMPTS - 1:
                        break
                    # Cut short while being read: what is here may not follow what was read before.
                    self.forget()
                value = self._count(data)
        except BaseException:
            self.forget()
            raise
        if len(data) == wanted:
            self.source, self.stamp, self.value = source, stamp, value
        else:
            self.forget()
        return value

    def _grown(self, file, source: tuple, stamp: tuple) -> bool:
        """Whether this is the file read before with more after it."""
        if self.summary is None or self.source != source or self.stamp is None or stamp[0] <= self.stamp[0]:
            return False
        file.seek(0)
        if file.read(len(self.head)) != self.head:
            return False
        file.seek(self.offset - len(self.tail))
        return file.read(len(self.tail)) == self.tail

    def _count(self, data: bytes):
        end = data.rfind(b"\n") + 1
        done = data[:end]
        for record in records_in(done):
            self.summary.add(record)
        self.offset += end
        if len(self.head) < WINDOW:
            self.head += done[:WINDOW - len(self.head)]
        self.tail = (self.tail + done[-WINDOW:])[-WINDOW:]
        # A line without its newline counts now, and is read again once there is more.
        return self.summary.result(list(records_in(data[end:])))

    def _whole(self, path: Path, file, source: tuple, stamp: tuple, summary: Summary):
        """A compressed file can't be continued: all of it, whenever it changes."""
        self.forget()
        for record in json_lines(path):
            summary.add(record)
        value = summary.result([])
        after, now = os.fstat(file.fileno()), os.stat(path)
        if (now.st_dev, now.st_ino) == source[1:] and (after.st_size, after.st_mtime_ns, after.st_ctime_ns) == stamp:
            self.source, self.stamp, self.value = source, stamp, value
        return value


class LiveLogs:
    """The live sessions' transcripts, by agent process. Safe from several threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._logs: OrderedDict[int, _Log] = OrderedDict()

    def read(self, pid: int, path: Path, summary: Callable[[], Summary]):
        """`summary` of the file's records, as a copy the caller may change. Raises what reading it raises."""
        with self._lock:
            log = self._logs.get(pid) or _Log()
            self._logs[pid] = log
            self._logs.move_to_end(pid)
            while len(self._logs) > MAX_LOGS:
                self._logs.popitem(last=False)
        with log.lock:
            return copy.deepcopy(log.read(path, summary))

    def keep(self, pids: set[int]) -> None:
        """Drop what was kept for processes not in `pids`."""
        with self._lock:
            for pid in self._logs.keys() - pids:
                del self._logs[pid]
