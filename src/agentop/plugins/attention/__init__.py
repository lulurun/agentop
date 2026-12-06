"""Mark sessions that were working and have stopped, so they are likely waiting for you."""

from __future__ import annotations


def register(api):
    monitor = api.status_monitor
    last_waiting = set()

    def on_scan(sessions):
        nonlocal last_waiting
        waiting = monitor.waiting()
        if set(waiting) != last_waiting:
            last_waiting = set(waiting)
            api.emit({"waiting": waiting})

    api.on("scan", on_scan)

    def reset():
        nonlocal last_waiting
        last_waiting = set()

    api.on_disable(reset)

    @api.routes.get("/state")
    def state():
        watcher = monitor.watcher
        return {"waiting": monitor.waiting(), "stats": watcher.stats, "quiet_seconds": watcher.quiet_seconds}
