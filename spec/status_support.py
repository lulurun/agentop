"""The production status feed, recorded for the busy/idle spec, and what its observations must show."""

import json
import socket
import threading
import time
from pathlib import Path

BUSY = ("working",)
# `idle`: no turn yet. `done`: a turn ended, or a screen-only tool went quiet.
IDLE = ("idle", "done")


class Recorder(threading.Thread):
    """Every status the attention plugin publishes for one session, as its feed socket delivers it."""

    def __init__(self, path: Path, session: str):
        super().__init__(daemon=True)
        self.path, self.session = path, session
        self.seen: list[dict] = []
        self.error: str | None = None
        self._halt = threading.Event()

    def run(self) -> None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.connect(str(self.path))
                connection.sendall(json.dumps({"session_id": self.session}).encode() + b"\n")
                connection.settimeout(0.5)
                pending = b""
                while not self._halt.is_set():
                    try:
                        data = connection.recv(4096)
                    except TimeoutError:
                        continue
                    if not data:
                        raise OSError("the status feed closed")
                    pending += data
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        self.seen.append({"at": time.time(), **json.loads(line)})
        except (OSError, ValueError) as exc:
            self.error = f"{type(exc).__name__}: {exc}"

    def latest(self) -> dict | None:
        assert self.error is None, f"status recording stopped: {self.error}"
        return self.seen[-1] if self.seen else None

    def stop(self) -> None:
        self._halt.set()
        self.join(timeout=5)


def states_between(seen: list[dict], start: float, end: float) -> list[str]:
    """The state in effect at `start`, then each one published up to `end`."""
    before = [o for o in seen if o["at"] <= start]
    return [o["state"] for o in before[-1:] + [o for o in seen if start < o["at"] <= end]]


def check_transition(seen: list[dict], sent: float, began: float, ended: float, margin: float) -> dict:
    """Idle before the prompt, busy for all of the command's run, idle after it. Raises AssertionError."""
    assert ended - began > 2 * margin, "the command was too short to observe"
    initial = states_between(seen, sent, sent)
    assert initial and initial[0] in IDLE, f"not idle before the prompt: {initial}"
    during = states_between(seen, began + margin, ended)
    assert during and all(s in BUSY for s in during), f"not busy for the whole command: {during}"
    assert not any(o["state"] == "input" for o in seen), "the session asked for input"
    final = seen[-1]
    assert final["state"] in IDLE and final["since"] >= ended and final["at"] >= ended, \
        f"no fresh idle after the command: {final}"
    busy_at = next(o["at"] for o in seen if o["at"] > sent and o["state"] in BUSY)
    return {"initial": initial[0], "busy_observed_at": busy_at, "during": during,
            "final": final["state"], "final_since": final["since"]}
