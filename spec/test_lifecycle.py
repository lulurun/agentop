"""One live session per installed agent CLI: start, reply, clear, reply, stop. Uses real model turns."""

import json
import os
import shutil
import time
import uuid
from pathlib import Path

import lifecycle_support as support
import psutil
import pytest

from agentop import agentclis, tmux
from agentop.paths import HOME_ENV


def pytest_generate_tests(metafunc):
    outer = os.environ.get(support.OUTER_ENV)
    if not outer:
        params = [pytest.param(None, "Run behavior specs through agentop spec.", id="no-catalogue")]
    else:
        try:
            found = support.installed_tools(Path(outer) / "cli_models.json")
            params = [pytest.param(name, None, id=name) for name in sorted(found)]
        except support.CatalogueError as exc:
            params = [pytest.param(None, str(exc), id="no-catalogue")]
    metafunc.parametrize(("tool", "problem"), params)


def test_session_lifecycle(tool, problem, spec_workspace, agentop, tmp_path, monkeypatch):
    if problem:
        pytest.fail(problem, pytrace=False)
    agent = agentclis.get_agent(tool)
    assert agent is not None, f"{tool} is marked installed but Agentop has no adapter for it"
    assert shutil.which(agent.binary), f"{tool} is marked installed but {agent.binary} isn't on PATH"

    data = spec_workspace / ".agentop"
    outer = Path(os.environ[support.OUTER_ENV])
    entry = support.installed_tools(outer / "cli_models.json")[tool]
    shutil.copyfile(outer / "cli_models.json", data / "cli_models.json")
    # Without its own port, `send` would call the service on the default one.
    (data / "config.toml").write_text(f"port = {support.free_port()}\n")

    assert os.environ.get(tmux.SOCKET_ENV) == "spec"
    assert Path(os.environ["TMUX_TMPDIR"]).is_relative_to(spec_workspace)
    assert os.environ[HOME_ENV] == str(data)

    case = uuid.uuid4().hex
    short = f"spec-{tool[:4]}-{case[:8]}"
    cwd = tmp_path / "cwd"
    isolation = support.Isolation(tool, tmp_path / "cli", cwd)
    evidence = {"tool": tool, "version": entry.get("version"), "model": support.model_for(tool, entry), "steps": []}
    session = {"name": None}
    started = time.monotonic()

    def step(name, **facts):
        evidence["steps"].append({"step": name, "at": round(time.monotonic() - started, 1), **facts})

    def cli(*args, seconds):
        result = agentop(*args, timeout=seconds, check=False)
        assert result.returncode == 0, support.redact(f"agentop {args[0]} failed:\n{result.stdout}\n{result.stderr}")
        return result

    def screen(escapes=False):
        return tmux.CapturePane.screen(session["name"], escapes) if session["name"] else ""

    def ready():
        """Idle and empty input line, unchanged readiness for a moment."""
        since = {"at": None}

        def check():
            shown = screen(escapes=True)
            if support.BANNERS.get(tool, "") not in screen() and since["at"] is None:
                return False
            if agent.input_problem(shown) is not None:
                since["at"] = None
                return False
            since["at"] = since["at"] or time.monotonic()
            return time.monotonic() - since["at"] >= 3

        return check

    def exchange(label):
        nonce = f"{label}{uuid.uuid4().hex[:6]}"
        expected = f"PONG-{nonce}"
        cli("send", short, f"Use no tools. Reply with exactly: {expected}",
            seconds=support.timeout("control"))
        path = support.wait(f"the assistant's {label} reply",
                            lambda: support.replied(agent, isolation.transcripts(), expected), support.timeout("response"))
        step(f"reply-{label}", transcript=str(path.relative_to(isolation.root)))
        return expected, path

    def pane():
        panes = tmux.Session.list_panes(session["name"], "#{pane_id} #{pane_pid} #{pane_current_path}")
        assert len(panes) == 1, panes
        pane_id, pane_pid, path = panes[0].split(" ", 2)
        return pane_id, int(pane_pid), path

    try:
        isolation.prepare()
        added, removed = isolation.environment(case)
        for name in removed:
            monkeypatch.delenv(name, raising=False)
        for name, value in added.items():
            monkeypatch.setenv(name, value)

        deadline = time.monotonic() + support.timeout("startup")
        model = ["--model", evidence["model"]] if evidence["model"] else []
        result = cli("start", short, "--tool", tool, "--cwd", str(cwd), "--project", "default", "--no-remote-control",
                     *model, seconds=support.timeout("startup"))
        session["name"] = next(line.split()[-1] for line in result.stdout.splitlines() if line.startswith("Started:"))
        support.wait("an input-ready screen", ready(), max(0.0, deadline - time.monotonic()))

        rows = json.loads(cli("list", "--json", seconds=support.timeout("control")).stdout)
        row = next(r for r in rows if r["name"] == session["name"])
        record = json.loads((data / "projects" / "default" / ".project" / "sessions.json").read_text())["sessions"][session["name"]]
        pane_id, pane_pid, pane_cwd = pane()
        agent_id = support.identity(record["agent_pid"])
        process = psutil.Process(agent_id[0])
        assert session["name"].startswith(f"{short}-")
        assert (row["managed"], row["tool"], row["display_name"]) == (True, tool, short)
        assert agent.matches(process.name(), " ".join(process.cmdline()))
        assert abs(record["agent_started"] - agent_id[1]) < 0.01
        assert pane_pid in [p.pid for p in process.parents()]
        assert Path(process.cwd()) == cwd == Path(pane_cwd)
        step("started", session=session["name"], pid=agent_id[0], process_started=agent_id[1], pane=pane_id, pane_pid=pane_pid)

        first, before = exchange("one")
        support.wait("the turn to finish", ready(), support.timeout("response"))
        assert first in screen(), "the first exchange isn't on screen, so its disappearance would prove nothing"

        cli("clear", short, seconds=support.timeout("control"))
        support.wait("the old exchange to leave the screen", lambda: first not in screen(), support.timeout("control"))
        support.wait("input to be ready after clear", ready(), support.timeout("control"))
        assert support.alive(agent_id), "clear ended the agent"
        assert pane()[:2] == (pane_id, pane_pid), "clear changed the pane"
        step("cleared", screen=support.redact(screen())[-1500:])

        _, after = exchange("two")
        support.assert_fresh(agent, isolation.transcripts(), before, after, first)
        assert support.alive(agent_id) and pane()[:2] == (pane_id, pane_pid)
        support.wait("the second turn to finish", ready(), support.timeout("response"))
        step("fresh-conversation")

        owned = {agent_id, support.identity(pane_pid)}
        for child in psutil.Process(pane_pid).children(recursive=True):
            try:
                owned.add((child.pid, child.create_time()))
            except psutil.Error:
                pass
        cli("stop", short, seconds=support.timeout("control"))
        support.wait("the session's processes to exit", lambda: not any(map(support.alive, owned)), support.timeout("control"))
        assert not tmux.Session.has(session["name"])
        assert not any(line.startswith(f"{pane_id} ") for line in
                       tmux.run("list-panes", "-a", "-F", "#{pane_id} ", text=True).stdout.splitlines())
        step("stopped", processes=sorted(pid for pid, _ in owned))
        evidence["result"] = "passed"
    except BaseException as exc:
        evidence["result"] = "failed"
        evidence["error"] = support.redact(f"{type(exc).__name__}: {exc}")[:4000]
        if session["name"]:
            (tmp_path / "failure-pane.txt").write_text(support.redact(tmux.CapturePane.scrollback(session["name"])))
            (tmp_path / "failure-screen-escapes.txt").write_text(repr(support.redact(screen(escapes=True))))
        raise
    finally:
        survivors = []

        def stop_session():
            if session["name"] and tmux.Session.has(session["name"]):
                agentop("stop", short, timeout=support.timeout("control"), check=False)

        def stop_tmux():
            tmux.run("kill-server", timeout=10)

        def stop_processes():
            survivors.extend(support.reap(case))
            assert not survivors, f"processes survived cleanup: {survivors}"

        failed = support.run_all(stop_session, stop_tmux, stop_processes, isolation.remove_secrets)
        evidence["cleanup"] = failed or "clean"
        (tmp_path / "evidence.json").write_text(support.redact(json.dumps(evidence, indent=2)))
        print(f"\n{tool}: {evidence.get('result', 'failed')}; evidence {tmp_path / 'evidence.json'}")
        if failed and evidence.get("result") == "passed":
            pytest.fail(f"cleanup failed: {failed}")
