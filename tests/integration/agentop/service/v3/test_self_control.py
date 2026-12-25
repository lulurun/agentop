"""A service started by hand with `agentop serve` restarts, stops, and updates itself.

Each test runs a real `agentop serve` in its own process, with its own data
directory and tmux server. The update tests swap in a stand-in script, so
nothing here touches the real install.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import psutil
import pytest

from tests.support.fixtures import kill_tmux_server
from tests.support.live_service import run_service


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ServiceExited(AssertionError):
    """The process ByHand was waiting for ended without serving."""


class ByHand:
    LAUNCHES = 3  # another port each time, and only when serve found its port taken

    def __init__(self, tmp_path: Path, **env: str):
        self.home = tmp_path / "state"
        # Its own home too: serve installs skills under ~/.claude as it starts.
        (tmp_path / "home").mkdir(exist_ok=True)
        # serve won't start without an agent tool: stand-ins, so the host's own are never needed or run.
        tools = tmp_path / "tools"
        tools.mkdir(exist_ok=True)
        for name in ("claude", "codex", "agy"):
            (tools / name).write_text("#!/bin/sh\n")
            (tools / name).chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path / "home"),
            "AGENTOP_HOME": str(self.home),
            "AGENTOP_TMUX_SOCKET": f"agentop-self-{os.getpid()}-{tmp_path.name}",
            **env,
        }
        self.stderr = tmp_path / "serve.stderr"
        self.http = None
        self.recovery = None
        self.launch()

    def launch(self):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}/api/v3"
        with self.stderr.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "agentop.cli", "serve", "--port", str(self.port), "--name", "by-hand"],
                env=self.env,
                stdout=subprocess.DEVNULL,
                stderr=log,
            )

    def start(self):
        for launch in range(1, self.LAUNCHES + 1):
            try:
                self.wait_up()
                break
            except ServiceExited:
                if launch == self.LAUNCHES or "address already in use" not in self.errors().lower():
                    raise
                self.launch()
        # Our process holds the port, so the service.json in our home is the one it serves.
        token = (self.home / "service.json").read_text()
        import json

        added = httpx.post(
            f"{self.base}/auth", json={"name": "test"}, headers={"Authorization": f"Bearer {json.loads(token)['token']}"}
        )
        self.http = httpx.Client(base_url=self.base, headers={"Authorization": f"Bearer {added.json()['token']}"}, timeout=10)
        assert self.http.get("/conn/info").json()["pid"] == self.process.pid

    def errors(self) -> str:
        return self.stderr.read_text(errors="replace")[-4000:]

    def answers(self) -> bool:
        try:
            return httpx.get(f"{self.base}/conn/health", timeout=1).status_code == 200
        except httpx.HTTPError:
            return False

    def owns_port(self, pid: int) -> bool:
        """Whether `pid` or a child of it is what listens on our port: health alone doesn't say who answered."""
        try:
            root = psutil.Process(pid)
            return any(
                c.status == psutil.CONN_LISTEN and c.laddr.port == self.port
                for p in [root, *root.children(recursive=True)]
                for c in p.net_connections("tcp")
            )
        except psutil.Error:
            return False

    def wait_up(self, timeout: float = 20):
        """Until our own service answers: serve, or the updater's shell and the serve it started."""
        owner = self.recovery or self.process
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if owner.poll() is not None:
                raise ServiceExited(f"the service exited with {owner.returncode}:\n{self.errors()}")
            if self.answers() and self.owns_port(owner.pid):
                return
            time.sleep(0.1)
        raise AssertionError(f"the service did not come up:\n{self.errors()}")

    def wait_down(self, timeout: float = 10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.answers():
                return
            time.sleep(0.02)
        raise AssertionError("the service did not go down")

    def wait_restarted(self, since: float, timeout: float = 20) -> float:
        """Until the service answering started after `since`: the one being replaced answers for a moment too."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with contextlib.suppress(httpx.HTTPError):
                started = self.http.get("/conn/info").json()["started_at"]
                if started > since:
                    return started
            time.sleep(0.05)
        raise AssertionError(f"the service did not restart:\n{self.errors()}")

    def close(self):
        try:
            if self.http is not None:
                self.http.close()
            if self.recovery is not None and self.recovery.poll() is None:
                children = psutil.Process(self.recovery.pid).children(recursive=True)
                for child in children:
                    if "python" in child.name():
                        child.terminate()
                try:
                    self.recovery.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(self.recovery.pid, signal.SIGKILL)
                    self.recovery.wait()
            if self.process.poll() is None:
                self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        finally:
            kill_tmux_server(self.env["AGENTOP_TMUX_SOCKET"])


@pytest.fixture
def by_hand(tmp_path):
    services = []

    def start(**env):
        service = ByHand(tmp_path, **env)
        services.append(service)
        service.start()
        return service

    yield start
    for service in services:
        service.close()


def test_restart_keeps_the_process_and_runs_the_code_again(by_hand):
    s = by_hand()
    before = s.http.get("/conn/info").json()
    assert before["manager"] == "self"
    assert before["capabilities"] == {"stop": True, "restart": True, "update": True}
    assert s.http.post("/ops/restart").status_code == 202
    s.wait_down()
    s.wait_up()
    after = s.http.get("/conn/info").json()
    assert after["pid"] == before["pid"] == s.process.pid
    assert after["started_at"] > before["started_at"]
    assert s.process.poll() is None


def test_stop_ends_the_process(by_hand):
    s = by_hand()
    assert s.http.post("/ops/stop").status_code == 202
    assert s.process.wait(15) == 0


def test_the_cli_restarts_and_stops_it_through_the_service(by_hand):
    s = by_hand()
    (s.home / "config.toml").write_text(f"port = {s.port}\n")

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "agentop.cli", "service", *args], env=s.env, capture_output=True, text=True, timeout=30, check=False
        )

    status = cli("status")
    assert "by-hand: running" in status.stdout and "Started with agentop serve." in status.stdout
    assert cli("start").returncode != 0
    before = s.http.get("/conn/info").json()["started_at"]
    assert cli("restart").returncode == 0
    s.wait_restarted(before)
    assert cli("stop").returncode == 0
    assert s.process.wait(15) == 0
    assert "Nothing is answering" in cli("status").stdout


def stand_in(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "update.sh"
    script.write_text(f'#!/bin/bash\nHEALTH_URL="$AGENTOP_HEALTH_URL"\n{body}\n')
    return script


def test_an_update_restarts_it_and_ends(by_hand, tmp_path):
    marker = tmp_path / "restarted"
    script = stand_in(tmp_path, f'eval "$AGENTOP_RESTART_CMD" && touch {marker}')
    # A narrow terminal's COLUMNS, which ps would cut the service's command line to.
    s = by_hand(AGENTOP_UPDATE_SCRIPT=str(script), COLUMNS="20")
    before = s.http.get("/conn/info").json()["started_at"]
    assert s.http.post("/ops/update").status_code == 202
    deadline = time.monotonic() + 20
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert marker.exists()
    s.wait_restarted(before)
    # The updater was this process's child before the restart. It is reaped, not left running.
    deadline = time.monotonic() + 10
    while s.http.get("/ops/update").json()["running"] and time.monotonic() < deadline:
        time.sleep(0.2)
    assert s.http.get("/ops/update").json()["running"] is False


def test_an_update_is_running_until_its_script_ends(by_hand, tmp_path):
    release = tmp_path / "release"
    script = stand_in(tmp_path, f"while [ ! -f {release} ]; do sleep 0.1; done")
    s = by_hand(AGENTOP_UPDATE_SCRIPT=str(script))
    assert s.http.post("/ops/update").status_code == 202
    assert s.http.get("/ops/update").json()["running"] is True
    second = s.http.post("/ops/update")
    assert second.status_code == 409 and "already running" in second.json()["detail"]
    release.touch()
    deadline = time.monotonic() + 10
    while s.http.get("/ops/update").json()["running"] and time.monotonic() < deadline:
        time.sleep(0.1)
    assert s.http.get("/ops/update").json()["running"] is False


def test_if_the_new_version_died_the_updater_starts_it_again(by_hand, tmp_path):
    saved = tmp_path / "restart-command"
    script = stand_in(tmp_path, f'printf %s "$AGENTOP_RESTART_CMD" > {saved}')
    s = by_hand(AGENTOP_UPDATE_SCRIPT=str(script))
    assert s.http.post("/ops/update").status_code == 202
    deadline = time.monotonic() + 10
    while not saved.exists() and time.monotonic() < deadline:
        time.sleep(0.1)

    s.process.send_signal(signal.SIGKILL)
    s.process.wait(10)
    command = saved.read_text()
    assert command.endswith(" &); fi")
    # Keep the shell as the replacement's parent so it can reap it on shutdown.
    command = command.removesuffix(" &); fi") + " & wait); fi"
    s.recovery = subprocess.Popen(
        ["bash", "-c", command],
        env={**s.env, "HEALTH_URL": f"{s.base}/health"},
        start_new_session=True,
    )
    s.wait_up()
    pid = s.http.get("/conn/info").json()["pid"]
    assert pid != s.process.pid
    os.kill(pid, signal.SIGTERM)
    assert s.recovery.wait(timeout=15) == 0
    s.recovery = None
    s.wait_down()
    assert (s.home / "logs" / "serve.log").exists()


# ByHand itself: another program can take its port between picking it and serve binding it.


def pick_ports(monkeypatch, *ports: int) -> list[int]:
    """ByHand picks these ports first, then free ones; returns every port it picked."""
    queue, picked, pick = list(ports), [], free_port

    def next_port():
        picked.append(queue.pop(0) if queue else pick())
        return picked[-1]

    monkeypatch.setattr(sys.modules[__name__], "free_port", next_port)
    return picked


@contextmanager
def another_agentop():
    with run_service() as other:
        yield other.port


@contextmanager
def not_agentop():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        yield s.getsockname()[1]


def running_services() -> list[psutil.Process]:
    found = []
    for child in psutil.Process().children():
        with contextlib.suppress(psutil.NoSuchProcess):  # another test's, already gone
            if "by-hand" in child.cmdline():
                found.append(child)
    return found


@pytest.mark.parametrize("holder", [another_agentop, not_agentop])
def test_a_taken_port_is_left_for_another(by_hand, monkeypatch, holder):
    with holder() as taken:
        picked = pick_ports(monkeypatch, taken)
        s = by_hand()
        assert picked == [taken, s.port] and s.port != taken
        assert s.http.get("/conn/info").json()["pid"] == s.process.pid
        s.close()
    assert s.process.returncode is not None
    assert running_services() == []


def test_a_port_that_stays_taken_fails_with_the_reason(tmp_path, monkeypatch):
    with another_agentop() as taken:
        picked = pick_ports(monkeypatch, *[taken] * 10)
        s = ByHand(tmp_path)
        try:
            with pytest.raises(AssertionError, match="address already in use"):
                s.start()
        finally:
            s.close()
        assert picked == [taken] * 3
    assert s.http is None
    assert running_services() == []


def test_an_exit_for_another_reason_is_not_retried(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "config.toml").write_text('host = "0.0.0.0"\n')  # refused without TLS
    picked = pick_ports(monkeypatch)
    s = ByHand(tmp_path)
    try:
        with pytest.raises(AssertionError, match="Refusing to listen"):
            s.start()
    finally:
        s.close()
    assert len(picked) == 1 and s.process.returncode == 1
    assert running_services() == []


def test_a_start_that_breaks_off_leaves_no_process(tmp_path, monkeypatch):
    def broken(self, pid):
        raise RuntimeError("broke off")

    monkeypatch.setattr(ByHand, "owns_port", broken, raising=False)
    s = ByHand(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="broke off"):
            s.start()
        assert s.process.poll() is None
    finally:
        s.close()
    assert s.process.returncode is not None
    assert running_services() == []
