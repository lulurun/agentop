"""Idle, busy during a real tool call, idle again, as the service's status feed reports it. Uses real model turns."""

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import containment
import lifecycle_support as support
import psutil
import pytest
import send_support
import status_support

from agentop import harnesses
from agentop.core import tmux
from agentop.core.conversation import json_lines
from agentop.paths import HOME_ENV
from agentop.core.status.feed import socket_path

# Long enough that a screen which stays still during the call is told from an idle one.
COMMAND_SECONDS = 20
# The service scans every 2 s, so busy can trail the command's start by that much. Nothing excuses an early idle.
MARGIN = 3.0
# How long idle must hold at the end.
STABLE = 6.0


def pytest_generate_tests(metafunc):
    outer = os.environ.get(support.OUTER_ENV)
    if not outer:
        params = [pytest.param(None, "Run behavior specs through agentop spec.", id="no-catalogue")]
    else:
        try:
            found = support.installed_tools(Path(outer) / "harness_catalogue.json")
            params = [pytest.param(name, None, id=name) for name in sorted(found)]
        except support.CatalogueError as exc:
            params = [pytest.param(None, str(exc), id="no-catalogue")]
    metafunc.parametrize(("tool", "problem"), params)


def test_busy_idle(tool, problem, spec_workspace, agentop, tmp_path, monkeypatch):
    if problem:
        pytest.fail(problem, pytrace=False)
    agent = harnesses.get_agent(tool)
    assert agent is not None, f"{tool} is marked installed but Agentop has no adapter for it"
    assert shutil.which(agent.binary), f"{tool} is marked installed but {agent.binary} isn't on PATH"

    data = spec_workspace / ".agentop"
    outer = Path(os.environ[support.OUTER_ENV])
    entry = support.installed_tools(outer / "harness_catalogue.json")[tool]
    shutil.copyfile(outer / "harness_catalogue.json", data / "harness_catalogue.json")
    port = support.free_port()
    (data / "config.toml").write_text(f"port = {port}\n")
    # Only the status detector runs: other plugins would act on their own, some with model turns.
    from agentop.plugin_manifest import plugin_folders, plugin_roots

    (data / "state").mkdir(exist_ok=True)
    (data / "state" / "plugins.json").write_text(json.dumps(
        {folder.name: {"enabled": folder.name == "attention"} for folder in plugin_folders(plugin_roots())}))
    feed = socket_path(data / "state")
    assert feed.is_relative_to(spec_workspace), f"{spec_workspace} is too long for the feed socket; use a shorter --work-dir"

    assert os.environ.get(tmux.SOCKET_ENV) == "spec"
    assert Path(os.environ["TMUX_TMPDIR"]).is_relative_to(spec_workspace)
    assert os.environ[HOME_ENV] == str(data)

    case = uuid.uuid4().hex
    short = f"busy-{tool[:4]}-{case[:8]}"
    cwd = tmp_path / "cwd"
    isolation = support.Isolation(tool, tmp_path / "cli", cwd)
    sandbox = containment.Containment(spec_workspace, tmp_path / "sandbox")
    host_before = sandbox.host_state()
    token = f"DONE-{case[8:18]}"
    marker, probe = cwd / "markers.log", cwd / "probe.sh"
    evidence = {"tool": tool, "version": entry.get("version"), "model": support.model_for(tool, entry),
                "token": token, "steps": []}
    session = {"name": None}
    service = recorder = None
    screens: list[tuple[float, str]] = []
    started = time.monotonic()

    def step(name, **facts):
        evidence["steps"].append({"step": name, "at": round(time.monotonic() - started, 1), "time": time.time(), **facts})

    def cli(*args, seconds):
        result = agentop(*args, timeout=seconds, check=False)
        assert result.returncode == 0, support.redact(f"agentop {args[0]} failed:\n{result.stdout}\n{result.stderr}")
        return result

    def screen(escapes=False):
        return tmux.CapturePane.screen(session["name"], escapes) if session["name"] else ""

    def ready(banner=True):
        return support.ready_check(agent, tool, screen, banner=banner)

    def held(states, seconds):
        def check():
            latest = recorder.latest()
            return latest if latest and status_support.detail(latest) in states and time.time() - latest["at"] >= seconds else None

        return check

    def marks():
        try:
            lines = marker.read_text().splitlines()
        except OSError:
            return {}
        return {name: float(at) for name, at in (line.split() for line in lines)}

    def sample():
        screens.append((time.time(), screen()))

    def completed():
        sample()
        for path, messages in support.conversations(agent, isolation.transcripts()).items():
            for m in messages:
                if m.role == "assistant" and m.text.strip() == token:
                    return path, m

    try:
        isolation.prepare()
        added, removed = isolation.environment(case)
        for name in removed:
            monkeypatch.delenv(name, raising=False)
        for name, value in added.items():
            monkeypatch.setenv(name, value)
        cwd.mkdir(parents=True, exist_ok=True)
        probe.write_text(f"#!/bin/sh\necho \"start $(date +%s.%N)\" >> {marker}\nsleep {COMMAND_SECONDS}\n"
                         f"echo \"end $(date +%s.%N)\" >> {marker}\n")

        sandbox.prepare()
        evidence["containment"] = sandbox.verify()
        # The server's panes and the service's own tool runs are everything that executes an agent CLI.
        subprocess.run(sandbox.command(*tmux.argv("start-server", ";", "set-option", "-g", "exit-empty", "off")),
                       check=True, timeout=30)

        launched = time.time()
        with open(tmp_path / "service.log", "w") as log:
            service = subprocess.Popen(
                sandbox.command(sys.executable, "-m", "agentop.cli", "--data-dir", str(data), "serve", "--port", str(port)),
                cwd=spec_workspace, stdout=log, stderr=subprocess.STDOUT)

        def listening():
            assert service.poll() is None, "agentop serve exited; see service.log"
            return feed.is_socket()

        support.wait("the service's status feed", listening, support.timeout("startup"))
        step("service", pid=service.pid, port=port, feed=str(feed))

        def refreshed():
            found = json.loads((data / "harness_catalogue.json").read_text())
            return found if found["refreshed_at"] >= launched else None

        listed = support.wait("the service's own catalogue refresh", refreshed, support.timeout("startup"))
        evidence["service_refresh"] = {name: {k: e.get(k) for k in ("status", "version", "executable", "error")}
                                       for name, e in listed["tools"].items()}
        assert listed["tools"][tool]["status"] == "ok", evidence["service_refresh"][tool]

        deadline = time.monotonic() + support.timeout("startup")
        model = ["--model", evidence["model"]] if evidence["model"] else []
        result = cli("start", short, "--tool", tool, "--cwd", str(cwd), "--project", "default", "--no-remote-control",
                     *model, seconds=support.timeout("startup"))
        session["name"] = next(line.split()[-1] for line in result.stdout.splitlines() if line.startswith("Started:"))
        recorder = status_support.Recorder(feed, session["name"])
        recorder.start()
        support.wait("an input-ready screen", ready(), max(0.0, deadline - time.monotonic()))
        record = json.loads((data / "state" / "sessions.json").read_text())["sessions"][session["name"]]
        agent_id = support.identity(record["agent_pid"])
        # The agent shares the service's view: nothing outside the workspace is writable to it.
        assert os.readlink(f"/proc/{agent_id[0]}/ns/mnt") != os.readlink("/proc/self/ns/mnt")
        if tool == "antigravity":
            assert os.stat(f"/proc/{agent_id[0]}/exe").st_ino == sandbox.copy.stat().st_ino
            evidence["containment"]["agent_runs_copy"] = True
        initial = support.wait("Agentop to report idle", held(status_support.IDLE, 3), support.timeout("control"), poll=0.25)
        assert support.ready_check(agent, tool, screen, settle=0, banner=False)()
        step("initial-idle", session=session["name"], pid=agent_id[0], process_started=agent_id[1], status=initial)

        assert not marker.exists()
        sent = time.time()
        cli("send", short, f"Use your shell tool to run `sh {probe}` once, in the foreground, and wait until it "
            f"finishes. Then reply with exactly: {token}", seconds=support.timeout("control"))
        step("sent", sent=sent)

        def command_started():
            sample()
            return marks().get("start")

        support.wait("the command to start", command_started, support.timeout("response"), poll=0.25)
        path, message = support.wait("the assistant's completion token", completed,
                                     support.timeout("response") + COMMAND_SECONDS, poll=0.5)
        times = marks()
        assert set(times) == {"start", "end"}, f"the command did not finish before the reply: {times}"
        assert times["end"] - times["start"] >= COMMAND_SECONDS - 0.5
        assert sent < times["start"] and message.at is not None and message.at >= int(times["end"]), \
            f"completion out of order: sent {sent}, command {times}, reply {message.at}"
        calls = [c for p in support.conversations(agent, isolation.transcripts())
                 for c in send_support._CALLS[tool](json_lines(p)) if str(probe) in c.command]
        assert len(calls) == 1 and calls[0].result is not None, f"expected one completed tool call: {calls}"
        evidence["command"] = {**times, "tool_call": calls[0].id, "tool_command": calls[0].command[:300]}
        evidence["reply"] = {"transcript": str(path.relative_to(isolation.root)), "record": message.record,
                             "role": message.role, "written_at": message.at, "text": message.text}

        support.wait("Agentop to report idle again",
                     lambda: (s := held(status_support.IDLE, STABLE)()) and s["since"] >= times["end"] and s,
                     support.timeout("response"), poll=0.25)
        support.wait("input to be ready", ready(banner=False), support.timeout("control"))
        evidence["transition"] = status_support.check_transition(
            recorder.seen, sent, times["start"], times["end"], MARGIN)
        window = [text for at, text in screens if times["start"] + MARGIN <= at <= times["end"]]
        evidence["screen_during_command"] = {"samples": len(window), "distinct": len(set(window)),
                                             "last": support.redact(window[-1])[-1200:] if window else ""}
        rows = json.loads(cli("list", "--json", seconds=support.timeout("control")).stdout)
        row = next(r for r in rows if r["name"] == session["name"])
        assert row["managed"] and row["tool"] == tool and row["pid"] == agent_id[0]
        assert support.alive(agent_id) and tmux.Session.has(session["name"])
        step("final-idle", pid=agent_id[0])
        evidence["result"] = "passed"
    except BaseException as exc:
        evidence["result"] = "failed"
        evidence["error"] = support.redact(f"{type(exc).__name__}: {exc}")[:4000]
        evidence["marks"] = marks()
        if session["name"]:
            (tmp_path / "failure-pane.txt").write_text(support.redact(tmux.CapturePane.scrollback(session["name"])))
            (tmp_path / "failure-screen-escapes.txt").write_text(repr(support.redact(screen(escapes=True))))
        raise
    finally:
        survivors = []
        if recorder:
            recorder.stop()
            evidence["observations"] = recorder.seen
        signals = data / "state" / "signals"
        evidence["hook_events"] = [json.loads(line) for f in signals.glob("*.jsonl") for line in f.read_text().splitlines()
] if signals.is_dir() else []

        def stop_session():
            if session["name"] and tmux.Session.has(session["name"]):
                cli("stop", short, seconds=support.timeout("control"))

        def stop_service():
            if service and service.poll() is None:
                # bwrap doesn't pass signals on.
                for child in psutil.Process(service.pid).children() or [psutil.Process(service.pid)]:
                    child.terminate()
                try:
                    service.wait(15)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait(5)

        def stop_tmux():
            tmux.run("kill-server", timeout=10)

        def stop_processes():
            survivors.extend(support.reap(case))
            assert not survivors, f"processes survived cleanup: {survivors}"

        def verify_gone():
            assert tmux.Session.list_all() == {}, "the private tmux server still has sessions"
            assert not (service and psutil.pid_exists(service.pid) and service.poll() is None)
            feed.unlink(missing_ok=True)

        def remove_secrets():
            isolation.remove_secrets()
            left = [str(p) for p in isolation.secrets if p.exists()]
            assert not left, f"copied auth remains: {left}"

        def remove_signals():
            shutil.rmtree(signals, ignore_errors=True)

        changes = [(at, text) for i, (at, text) in enumerate(screens) if i == 0 or text != screens[i - 1][1]]
        (tmp_path / "screens.txt").write_text(support.redact("".join(f"=== {at:.1f}\n{text}\n" for at, text in changes)))

        def verify_host():
            evidence["host_binary"] = {"before": host_before, "after": sandbox.host_state()}
            assert evidence["host_binary"]["after"] == host_before, "the host binary changed during the run"

        def remove_copy():
            sandbox.copy.unlink(missing_ok=True)

        failed = support.run_all(stop_session, stop_service, stop_tmux, stop_processes, verify_gone, remove_secrets,
                                 remove_signals, verify_host, remove_copy)
        evidence["cleanup"] = failed or "clean"
        (tmp_path / "evidence.json").write_text(support.redact(json.dumps(evidence, indent=2)))
        print(f"\n{tool}: {evidence.get('result', 'failed')}; evidence {tmp_path / 'evidence.json'}")
        if failed and evidence.get("result") == "passed":
            pytest.fail(f"cleanup failed: {failed}")
