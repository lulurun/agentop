"""The service's events for its clients: who subscribed to which topics, and publishing to them.

A topic is the part of an event's type before its dot: `session` (snapshot, session.upserted, session.removed, session.state) or `plugin` (plugins, plugin).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable

TOPICS = ("session", "plugin")


def topic_of(event: dict) -> str:
    kind = event["type"]
    if kind == "snapshot":
        return "session"
    return kind.split(".", 1)[0].removesuffix("s")


def parse_topics(names: Iterable[str] | None) -> set[str]:
    """The known topics among `names`; every topic when none is named."""
    wanted = {n.strip() for n in names or () if n.strip()}
    return (wanted & set(TOPICS)) if wanted else set(TOPICS)


class Events:
    def __init__(self, resync: Callable[[], list[dict]]):
        # What a subscriber this far behind gets instead of what it missed: the snapshot.
        self._resync = resync
        self._subscribers: dict[asyncio.Queue, set[str]] = {}

    def subscribe(self, topics: set[str], first: list[dict]) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        for event in first:
            queue.put_nowait(event)
        self._subscribers[queue] = set(topics)
        return queue

    def topics(self, queue: asyncio.Queue) -> set[str]:
        return set(self._subscribers.get(queue, ()))

    def set_topics(self, queue: asyncio.Queue, topics: set[str]) -> None:
        if queue in self._subscribers:
            self._subscribers[queue] = set(topics)

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.pop(queue, None)

    def stats(self) -> dict[str, int]:
        return {"open": len(self._subscribers), "longest_queue": max((q.qsize() for q in self._subscribers), default=0)}

    def publish(self, event: dict) -> None:
        topic = topic_of(event)
        for queue, topics in self._subscribers.items():
            if topic not in topics:
                continue
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                while not queue.empty():
                    queue.get_nowait()
                for again in self._resync():
                    if topic_of(again) in topics:
                        queue.put_nowait(again)
