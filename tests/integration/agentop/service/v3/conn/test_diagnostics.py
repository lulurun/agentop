import asyncio
import json
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import psutil
import pytest
from fastapi.testclient import TestClient
from websockets.sync.client import connect

from agentop import measure
from agentop.api import create_app
from agentop.measure import MEASURES, PASSES
from agentop.service.v3.common import diagnostics
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import DEFAULT_ROOT, PluginHost
from tests.support.fixtures import signed_in
from tests.support.live_service import read_until, run_service
from tests.support.service import AUTH, TOKEN, QuietStream

V3 = "/api/v3"
ROUTE = V3 + "/conn/diagnostics"


@pytest.fixture
def client(tmp_path):
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "files", root / "files")
    stream = QuietStream()
    host = PluginHost(stream, roots=[root], data_dir=tmp_path / "home")
    app = create_app(Config(), Identity("service-token", "iid", "test"), stream, host, clients=signed_in(TOKEN))

    @app.get("/breaks/{what}")
    async def breaks(what: str):
        raise RuntimeError(f"broken by {what}")

    # Ahead of the web app, which is mounted at / when it is built.
    app.router.routes.insert(0, app.router.routes.pop())
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def read(client):
    answer = client.get(ROUTE, headers=AUTH)
    assert answer.status_code == 200, answer.text
    return answer.json()


def templates(routes, prefix=""):
    """Every route's whole template; a newer FastAPI keeps an included router as one entry."""
    found = set()
    for r in routes:
        inner = getattr(r, "original_router", None)
        found |= templates(inner.routes, prefix + r.include_context.prefix) if inner else {prefix + r.path}
    return found


def route(report, method, name):
    return next((r for r in report["requests"]["routes"] if (r["method"], r["route"]) == (method, name)), None)


def test_it_needs_a_client_token_like_the_rest(client):
    assert client.get(ROUTE).status_code == 401
    assert client.get(ROUTE, headers={"Authorization": "Bearer service-token"}).status_code == 401
    # The route that needs no token says nothing more than before.
    assert client.get(V3 + "/conn/health").json() == {"status": "ok"}


def test_requests_are_counted_by_template_with_refusals_and_errors_apart(client):
    for name in ("one", "two", "three"):
        client.get(f"{V3}/core/projects/{name}", headers=AUTH)
    client.get(V3 + "/core/projects/one")
    client.get("/breaks/this")
    report = read(client)
    found = route(report, "GET", "/core/projects/{name}")
    assert (found["samples"], found["refused"], found["failed"]) == (4, 4, 0)
    assert sum(found["buckets"]) == 4 and len(found["buckets"]) == len(report["limits"]["bucket_bounds_ms"]) + 1
    assert 0 < found["p50_ms"] <= found["p95_ms"] <= found["p99_ms"] <= found["max_ms"]
    assert route(report, "GET", "/breaks/{what}")["failed"] == 1
    assert report["requests"]["in_flight"] == 1


def test_nothing_a_request_carries_is_told(client, monkeypatch):
    # Every request is a slow one too, as those are told one by one.
    monkeypatch.setitem(measure.SLOW_MS, "request", 0.0)
    secret = "s3cr3tzqzqzq"
    headers = {"Authorization": f"Bearer {secret}", "User-Agent": secret, "Cookie": f"a={secret}", f"X-{secret}": secret,
               "Origin": f"https://{secret}.example", "Referer": f"https://{secret}.example/{secret}"}
    for auth in (headers, {**headers, **AUTH}):
        for path in (f"/{secret}", f"/app/{secret}", f"/breaks/{secret}", f"{V3}/{secret}", f"{V3}/core/projects/{secret}?q={secret}",
                     f"{V3}/core/sessions/{secret}/state?project={secret}", f"{V3}/plugin/{secret}/{secret}",
                     f"{V3}/plugin/files/list?session={secret}&path=/{secret}", f"{V3}/ui/dirs?path=/{secret}",
                     f"{V3}/core/projects/default/past_sessions/page?cursor={secret}"):
            client.get(path, headers=auth)
            client.request(secret.upper(), path, headers=auth)
            client.options(path, headers={**auth, "Access-Control-Request-Method": secret})
        client.post(f"{V3}/core/sessions/{secret}/send", json={"prompt": secret, "sender": secret}, headers=auth)
        client.post(V3 + "/core/projects", json={"name": f"/{secret}"}, headers=auth)
        client.post(V3 + "/auth", json={"name": secret}, headers=auth)
        client.post(f"{V3}/plugin/{secret}/enable", content=secret, headers=auth)
        client.post(V3 + "/auth/ticket", json={"purpose": "terminal", "session_id": secret}, headers=auth)
    text = client.get(ROUTE, headers=AUTH).text
    assert secret not in text.lower() and secret not in repr(MEASURES.routes).lower()
    # Beyond that secret: every name in the answer is one the code itself defines.
    report = json.loads(text)
    known = {"(unmatched)", "(preflight)", "(web app)", "(other routes)"}
    for app in (client.app, next(r.app for r in client.app.routes if getattr(r, "path", "") == V3)):
        known |= templates(app.routes)
    assert {r["route"] for r in report["requests"]["routes"]} <= known
    assert {s["name"].split(" ")[-1] for s in report["slow"] if not s["name"].startswith("(")} <= known
    assert route(report, "GET", "/plugin/files/list") and route(report, "GET", "/ui/dirs")
    assert route(report, None, "(unmatched)")["samples"] > 4 and route(report, None, "(preflight)")


def test_slow_operations_carry_only_the_template(client, monkeypatch):
    monkeypatch.setitem(measure.SLOW_MS, "request", 0.0)
    client.get(f"{V3}/core/projects/very-private?q=hush", headers=AUTH)
    client.get("/breaks/very-private")
    slow = read(client)["slow"]
    assert {"GET /core/projects/{name}", "GET /breaks/{what}"} <= {s["name"] for s in slow}
    assert set(slow[0]) == {"kind", "name", "ended_at", "ms"} and "private" not in json.dumps(slow)


def test_what_cannot_be_read_is_named_and_null_never_zero(client, monkeypatch):
    def denied(self):
        raise psutil.AccessDenied(msg="/home/private")

    def missing(self):
        raise AttributeError("num_fds")

    monkeypatch.setattr(psutil.Process, "memory_info", denied)
    monkeypatch.setattr(psutil.Process, "num_fds", missing, raising=False)
    monkeypatch.setattr(diagnostics.Sessions, "tmux_server_pid", staticmethod(lambda: None))
    monkeypatch.setattr(diagnostics, "_open_files_limit", lambda: None)
    report = read(client)
    why = {u["metric"]: u["reason"] for u in report["unavailable"]}
    assert set(why) == {"process.memory_bytes", "process.open_files", "process.open_files_limit",
                        "tmux.server_memory_bytes", "tmux.server_cpu_seconds"}
    for metric in why:
        part, name = metric.split(".")
        assert report[part][name] is None, metric
    assert "private" not in json.dumps(report)


def test_no_samples_yet_is_null_with_a_count_of_zero(client):
    report = read(client)
    assert [p["name"] for p in report["passes"]] == list(PASSES)
    for timing in (*report["passes"], report["loop_delay"]):
        assert timing["samples"] == 0
        assert {timing[k] for k in ("mean_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms")} == {None}
    assert {(p["last_ms"], p["last_at"]) for p in report["passes"]} == {(None, None)}


def test_it_answers_while_every_shared_thread_is_stuck(monkeypatch):
    monkeypatch.setattr(diagnostics, "TMUX_WAIT_SECONDS", 0.1)
    release = threading.Event()

    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        stuck = asyncio.ensure_future(asyncio.to_thread(release.wait))
        await asyncio.sleep(0)
        d = diagnostics.Diagnostics()

        async def ask():
            return await d.answer(None, "1", 1, {}, {})

        try:
            first = await ask()
            reading = d._reading
            await asyncio.gather(*(ask() for _ in range(5)))
            assert d._reading is reading, "those who ask meanwhile share one read"
        finally:
            release.set()
        await stuck
        await reading
        # Long enough for the real read, now that a thread is free.
        monkeypatch.setattr(diagnostics, "TMUX_WAIT_SECONDS", 5)
        return first, await ask()

    first, after = asyncio.run(scenario())
    assert first["process"]["shared_thread_wait_ms"] is None and first["process"]["memory_bytes"] > 0
    assert "process.shared_thread_wait_ms" in {u["metric"] for u in first["unavailable"]}
    assert after["process"]["shared_thread_wait_ms"] >= 0


def test_the_loops_delay_is_sampled_while_watched_and_then_no_timer_is_left(monkeypatch):
    monkeypatch.setattr(diagnostics, "PROBE_SECONDS", 0.01)
    monkeypatch.setattr(diagnostics, "WATCH_SECONDS", 0.2)
    MEASURES.reset()

    async def scenario():
        d = diagnostics.Diagnostics()
        await d.answer(None, "1", 1, {}, {})
        await asyncio.sleep(0.05)
        time.sleep(0.1)  # noqa: ASYNC251  # what it is there to see
        await asyncio.sleep(0.3)
        seen = MEASURES.loop_delay.samples
        await asyncio.sleep(0.1)
        assert not d._probing and MEASURES.loop_delay.samples == seen
        return seen

    assert asyncio.run(scenario()) > 3
    assert MEASURES.loop_delay.max_ms > 50


def eventually(ask, check, timeout=5):
    deadline = time.monotonic() + timeout
    while not check(report := ask()):
        assert time.monotonic() < deadline, report
        time.sleep(0.05)
    return report


def test_a_live_service_reports_its_terminals_passes_and_tmux(fake_agents):
    with run_service() as live:
        session = live.create()["id"]
        ticket = live.ticket("terminal", session)
        url = f"ws://127.0.0.1:{live.port}/api/v3/core/sessions/{session}/terminal?ticket={ticket}&readonly=true"

        def ask():
            return live.http.get("/conn/diagnostics").json()

        with live.events(), live.terminal(session) as typing, connect(url) as watching:
            for ws in (typing, watching):
                while '"ready"' not in str(ws.recv(timeout=5)):
                    pass
            typing.send(b"typed-here\r")
            read_until(typing, "typed-here")
            watching.send(b"dropped")
            watching.send(json.dumps({"type": "pause"}))
            report = eventually(ask, lambda r: r["terminals"]["paused"] == 1)
            terminals = report["terminals"]
            assert (terminals["open"], terminals["read_only"], terminals["opened"]) == (2, 1, 2)
            assert terminals["received_bytes"] == len("typed-here\r") and terminals["sent_bytes"] > 0
            assert report["events"]["open"] == 1
            assert report["tmux"]["clients"] == 2 and report["tmux"]["clients_memory_bytes"] > 0
            assert report["tmux"]["server_memory_bytes"] > 0
            sent = terminals["sent_bytes"]
        report = eventually(ask, lambda r: not r["terminals"]["open"])
        assert report["terminals"]["sent_bytes"] >= sent and report["tmux"]["clients_memory_bytes"] == 0
        report = eventually(ask, lambda r: all(p["samples"] for p in r["passes"] if p["name"].startswith("session_")))
        passes = {p["name"]: p for p in report["passes"]}
        assert passes["session_tick"]["last_at"] <= report["taken_at"]
        assert report["loop_delay"]["samples"] > 1
        assert not re.search(rf"{session}|{live.ident.token}|typed-here|/tmp", json.dumps(report))


def test_a_start_begins_every_count_again(client):
    client.get(V3 + "/core/projects", headers=AUTH)
    before = read(client)
    assert route(before, "GET", "/core/projects")
    with TestClient(client.app) as again:
        after = read(again)
    assert route(after, "GET", "/core/projects") is None
    assert after["started_at"] > before["started_at"]
    assert after["process"]["cpu_seconds"] < before["process"]["cpu_seconds"] + 1
