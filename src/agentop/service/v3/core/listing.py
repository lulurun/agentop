"""Past-session listings, bounded: threads of their own, one running per project, a short wait for a second.

A listing thread stuck on slow I/O can't be killed. At most RUNNING of them exist, in a pool no other route uses,
so a stall costs the listings these threads and nothing else; with all of them stuck a new listing is refused
at once (503) until one ends. A request given up on leaves at once, and its job too if nobody else wants it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

RUNNING = 3
WAIT_SECONDS = 5.0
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
    running: bool = False


def _refuse(message: str, code: str) -> HTTPException:
    return HTTPException(503, {"message": message, "code": code}, headers={"Retry-After": "2"})


class ListingGate:
    def __init__(self, running: int = RUNNING, wait: float = WAIT_SECONDS, answer: float = ANSWER_SECONDS):
        self.limit, self.wait, self.answer = running, wait, answer
        self.pool = ThreadPoolExecutor(running, thread_name_prefix="past-listing")
        self.active: dict[str, _Job] = {}
        self.pending: dict[str, _Job] = {}

    def stats(self) -> dict[str, int]:
        return {"running": len(self.active), "pending": len(self.pending)}

    async def run(self, request: Request, project: str, key: Hashable, fn: Callable[[], Any]):
        """`fn` in a listing thread, or the answer of the same request already on its way."""
        loop = asyncio.get_running_loop()
        job = self._job_for(loop, project, key, fn)
        job.askers += 1
        gone = asyncio.ensure_future(self._gone(request))
        try:
            waiter = asyncio.ensure_future(asyncio.wait({job.future}, timeout=self.answer))
            done, _ = await asyncio.wait({waiter, gone}, return_when=asyncio.FIRST_COMPLETED)
            if gone in done:
                waiter.cancel()
                raise HTTPException(408, {"message": "Given up on"})
            if not job.future.done():
                raise _refuse("The history listing is taking too long; it is still running", "slow")
            return job.future.result()
        finally:
            gone.cancel()
            job.askers -= 1
            if job.askers == 0 and not job.running and self.pending.get(project) is job:
                self._drop_pending(job)

    def _job_for(self, loop: asyncio.AbstractEventLoop, project: str, key: Hashable, fn: Callable[[], Any]) -> _Job:
        active, queued = self.active.get(project), self.pending.get(project)
        for job in (active, queued):
            if job and job.key == key:
                return job
        if active is None:
            if len(self.active) >= self.limit:
                raise _refuse("Too many history listings are still running; try again shortly", "busy")
            job = _Job(project, key, fn, loop.create_future())
            self._start(loop, job)
            return job
        if queued is not None:
            self._drop_pending(queued, _refuse("Replaced by a newer request", "superseded"))
        job = _Job(project, key, fn, loop.create_future())
        self.pending[project] = job
        job.timer = loop.call_later(self.wait, self._expire, job)
        return job

    def _expire(self, job: _Job) -> None:
        if self.pending.get(job.project) is job:
            self._drop_pending(job, _refuse("This project's previous listing is still running; try again shortly", "busy"))

    def _drop_pending(self, job: _Job, error: HTTPException | None = None) -> None:
        del self.pending[job.project]
        if job.timer:
            job.timer.cancel()
        if not job.future.done():
            if error:
                job.future.set_exception(error)
                job.future.exception()
            else:
                job.future.cancel()

    def _start(self, loop: asyncio.AbstractEventLoop, job: _Job) -> None:
        job.running = True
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
        queued = self.pending.pop(job.project, None)
        if queued is None:
            return
        if queued.timer:
            queued.timer.cancel()
        self._start(loop, queued)

    @staticmethod
    async def _gone(request: Request) -> None:
        while not await request.is_disconnected():
            await asyncio.sleep(POLL_SECONDS)


def gate(request: Request) -> ListingGate:
    state = request.app.state
    if not hasattr(state, "listing_gate"):
        state.listing_gate = ListingGate()
    return state.listing_gate
