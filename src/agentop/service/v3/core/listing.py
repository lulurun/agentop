"""Past-session listings, bounded: threads of their own, one running per project, a short fair queue behind them.

A listing thread stuck on slow I/O can't be killed. At most RUNNING of them exist, in a pool no other route uses.
Requests wait their turn (round-robin between projects) for WAIT_SECONDS, in queues of bounded length; a full queue
or an expired wait is refused with 503. A request given up on leaves at once, and its job with it if nobody else wants it.
A request joins only a job that has not started, so its answer is never read from before it was asked.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Hashable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

RUNNING = 3
QUEUED_PER_PROJECT = 4
QUEUED_IN_ALL = 12
WAIT_SECONDS = 10.0
ANSWER_SECONDS = 30.0
POLL_SECONDS = 0.2


@dataclass(eq=False)
class _Job:
    project: str
    key: Hashable
    fn: Callable[[], Any]
    future: asyncio.Future
    askers: int = 0
    timer: asyncio.TimerHandle | None = None
    started: bool = False


def _refuse(message: str, code: str) -> HTTPException:
    return HTTPException(503, {"message": message, "code": code}, headers={"Retry-After": "2"})


class ListingGate:
    def __init__(self, running: int = RUNNING, wait: float = WAIT_SECONDS, answer: float = ANSWER_SECONDS,
                 per_project: int = QUEUED_PER_PROJECT, queued: int = QUEUED_IN_ALL):
        self.limit, self.wait, self.answer = running, wait, answer
        self.per_project, self.queued_limit = per_project, queued
        self.pool = ThreadPoolExecutor(running, thread_name_prefix="past-listing")
        self.active: dict[str, _Job] = {}
        self.queues: dict[str, deque[_Job]] = {}
        self.order: deque[str] = deque()

    def stats(self) -> dict[str, int]:
        return {"running": len(self.active), "queued": sum(len(q) for q in self.queues.values())}

    async def run(self, request: Request, project: str, key: Hashable, fn: Callable[[], Any]):
        """`fn` in a listing thread, or the answer of the same request waiting for its turn."""
        loop = asyncio.get_running_loop()
        job = self._job_for(loop, project, key, fn)
        job.askers += 1
        gone = asyncio.ensure_future(self._gone(request))
        waiter = asyncio.ensure_future(asyncio.wait({job.future}, timeout=self.answer))
        try:
            done, _ = await asyncio.wait({waiter, gone}, return_when=asyncio.FIRST_COMPLETED)
            if gone in done:
                raise HTTPException(408, {"message": "Given up on"})
            if not job.future.done():
                raise _refuse("The history listing is taking too long; it is still running", "slow")
            return job.future.result()
        finally:
            gone.cancel()
            waiter.cancel()
            job.askers -= 1
            if job.askers == 0 and not job.started:
                self._dequeue(job)

    def _job_for(self, loop: asyncio.AbstractEventLoop, project: str, key: Hashable, fn: Callable[[], Any]) -> _Job:
        queue = self.queues.get(project)
        for job in queue or ():
            if job.key == key:
                return job
        job = _Job(project, key, fn, loop.create_future())
        if not queue and project not in self.active and len(self.active) < self.limit:
            self._start(loop, job)
            return job
        if len(queue or ()) >= self.per_project or self.stats()["queued"] >= self.queued_limit:
            raise _refuse("Too many history listings are waiting; try again shortly", "busy")
        if queue is None:
            self.queues[project] = queue = deque()
            self.order.append(project)
        queue.append(job)
        job.timer = loop.call_later(self.wait, self._expire, job)
        return job

    def _expire(self, job: _Job) -> None:
        if not job.future.done():
            job.future.set_exception(_refuse("Listings are still busy with earlier requests; try again shortly", "busy"))
            job.future.exception()
        self._dequeue(job)

    def _dequeue(self, job: _Job) -> bool:
        queue = self.queues.get(job.project)
        if queue is None or job not in queue:
            return False
        queue.remove(job)
        if job.timer:
            job.timer.cancel()
        if not queue:
            del self.queues[job.project]
            self.order.remove(job.project)
        if not job.future.done():
            job.future.cancel()
        return True

    def _start(self, loop: asyncio.AbstractEventLoop, job: _Job) -> None:
        job.started = True
        self.active[job.project] = job
        work = loop.run_in_executor(self.pool, job.fn)
        work.add_done_callback(lambda done: self._finished(loop, job, done))

    def _finished(self, loop: asyncio.AbstractEventLoop, job: _Job, done: asyncio.Future) -> None:
        del self.active[job.project]
        if not job.future.done():
            error = done.exception()
            job.future.set_exception(error) if error else job.future.set_result(done.result())
        if not job.future.cancelled():
            job.future.exception()
        self._dispatch(loop)

    def _dispatch(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start the next waiting request of the project that has waited longest, while threads are free."""
        while len(self.active) < self.limit:
            project = next((p for p in self.order if p not in self.active), None)
            if project is None:
                return
            queue = self.queues[project]
            job = queue.popleft()
            if job.timer:
                job.timer.cancel()
            self.order.remove(project)
            if queue:
                self.order.append(project)
            else:
                del self.queues[project]
            self._start(loop, job)

    @staticmethod
    async def _gone(request: Request) -> None:
        while not await request.is_disconnected():
            await asyncio.sleep(POLL_SECONDS)


def gate(request: Request) -> ListingGate:
    state = request.app.state
    if not hasattr(state, "listing_gate"):
        state.listing_gate = ListingGate()
    return state.listing_gate
