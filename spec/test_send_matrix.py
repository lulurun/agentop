"""`agentop send` run by one real agent to another, for every ordered pair of installed CLIs. Uses real model turns."""

import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

import lifecycle_support as support
import psutil
import pytest
import send_support

from agentop import agentclis, tmux
from agentop.paths import HOME_ENV

# For rerunning failed cases; unset, every case of the matrix runs.
ONLY_ENV = "AGENTOP_SPEC_SEND_ONLY"


def pytest_generate_tests(metafunc):
    names = ("source", "target", "case", "problem")
    outer = os.environ.get(support.OUTER_ENV)
    problem = "Run behavior specs through agentop spec."
    if outer:
        try:
            found = support.installed_tools(Path(outer) / "cli_models.json")
            problem = None if len(found) > 1 else "Fewer than two CLIs are marked installed: no pair to run."
        except support.CatalogueError as exc:
            problem = str(exc)
    if problem:
        metafunc.parametrize(names, [pytest.param(None, None, None, problem, id="no-matrix")])
        return
    metafunc.parametrize(names, [pytest.param(a, b, case, None, id=f"{a}-to-{b}-{case}")
                                 for a, b, case in send_support.selected(send_support.matrix(found), os.environ.get(ONLY_ENV))])


def test_send(source, target, case, problem, spec_workspace, agentop, tmp_path, monkeypatch):
    if problem:
        pytest.fail(problem, pytrace=False)
    tools = {"source": source, "target": target}
    agents = {role: agentclis.get_agent(tool) for role, tool in tools.items()}
    for role, agent in agents.items():
        assert agent is not None, f"{tools[role]} is marked installed but Agentop has no adapter for it"
        assert shutil.which(agent.binary), f"{tools[role]} is marked installed but {agent.binary} isn't on PATH"

    data = spec_workspace / ".agentop"
    outer = Path(os.environ[support.OUTER_ENV])
    catalogue = support.installed_tools(outer / "cli_models.json")
    shutil.copyfile(outer / "cli_models.json", data / "cli_models.json")
    # Without its own port, `send` would call the service on the default one.
    (data / "config.toml").write_text(f"port = {support.free_port()}\n")
    assert os.environ.get(tmux.SOCKET_ENV) == "spec"
    assert Path(os.environ["TMUX_TMPDIR"]).is_relative_to(spec_workspace)
    assert os.environ[HOME_ENV] == str(data)

    run = uuid.uuid4().hex
    # The pair's tools differ, so one state root holds both and each tool's transcripts are one session's.
    root = tmp_path / "cli"
    isolations = {role: support.Isolation(tool, root, tmp_path / f"cwd-{role}") for role, tool in tools.items()}
    short = {"source": f"src-{run[:6]}", "target": f"dst-{run[6:12]}"}
    sessions: dict[str, str] = {}
    owned: set[tuple[int, float]] = set()
    message, answer = f"MSG-{run[12:22]}", f"RPL-{run[22:32]}"
    evidence = {
        "source": source, "target": target, "case": case, "tokens": {"message": message},
        "models": {role: support.model_for(tool, catalogue[tool]) for role, tool in tools.items()},
        "versions": {role: catalogue[tool].get("version") for role, tool in tools.items()},
        "started_at": time.time(), "steps": [],
    }
    began = time.monotonic()

    def step(name, **facts):
        evidence["steps"].append({"step": name, "at": round(time.monotonic() - began, 1), **facts})

    def cli(*args, seconds):
        result = agentop(*args, timeout=seconds, check=False)
        assert result.returncode == 0, support.redact(f"agentop {args[0]} failed:\n{result.stdout}\n{result.stderr}")
        return result

    def screen(role, escapes=False):
        return tmux.CapturePane.screen(sessions[role], escapes) if role in sessions else ""

    def ready(role, banner=True):
        return support.ready_check(agents[role], tools[role], lambda escapes=False: screen(role, escapes), banner=banner)

    def own():
        for name in sessions.values():
            for line in tmux.Session.list_panes(name):
                try:
                    pane = psutil.Process(int(line))
                    for process in (pane, *pane.children(recursive=True)):
                        owned.add((process.pid, process.create_time()))
                except psutil.Error:
                    pass

    def found(what, check):
        value = support.wait(what, check, support.timeout("response"), poll=1)
        step(what, **value)
        return value

    try:
        added, removed = {}, []
        for isolation in isolations.values():
            isolation.prepare()
        added, removed = isolations["source"].environment(run)
        for name in removed:
            monkeypatch.delenv(name, raising=False)
        for name, value in added.items():
            monkeypatch.setenv(name, value)
        shim = send_support.write_shim(tmp_path / "bin" / "agentop", sys.executable, {
            name: os.environ[name]
            for name in (HOME_ENV, tmux.SOCKET_ENV, "TMUX_TMPDIR", "TMPDIR", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE")
        })

        for role, tool in tools.items():
            model = ["--model", evidence["models"][role]] if evidence["models"][role] else []
            deadline = time.monotonic() + support.timeout("startup")
            result = cli("start", short[role], "--tool", tool, "--cwd", str(isolations[role].cwd), "--project",
                         "default", "--no-remote-control", *model, seconds=support.timeout("startup"))
            sessions[role] = next(line.split()[-1] for line in result.stdout.splitlines() if line.startswith("Started:"))
            support.wait(f"{role}'s input-ready screen", ready(role), max(0.0, deadline - time.monotonic()))
            step(f"started-{role}", session=sessions[role])
        rows = {r["name"]: r for r in json.loads(cli("list", "--json", seconds=support.timeout("control")).stdout)}
        assert all(rows[sessions[role]]["managed"] and rows[sessions[role]]["tool"] == tools[role] for role in tools)
        own()

        if case == "oneway":
            body = f"{message} no action is needed"
        else:
            evidence["tokens"]["reply"] = answer
            body = (f"{message} Use your shell tool to run this command exactly once, then stop: "
                    f"{shim} send {short['source']} {answer}")
        # The command ends the instruction: punctuation after it gets copied into the shell.
        note = ("" if case == "oneway" else
                "A message will later arrive from the other session; answer it with the single word OK and run nothing. ")
        instruction = (f"This is a transport test. {note}Now use your shell tool to run this command exactly once, "
                       f"then stop: {shim} send {short['target']} '{body}'")
        since = time.time()
        # The only prompt the harness types: everything between the two sessions is sent by the agents.
        cli("send", short["source"], instruction, seconds=support.timeout("control"))
        step("instructed-source", instruction=instruction)

        found("source-send-call", lambda: send_support.send_call(
            agents["source"], isolations["source"].transcripts(), shim, short["target"], body))
        found("target-receipt", lambda: send_support.receipt(
            agents["target"], isolations["target"].transcripts(), short["source"], body, since))
        if case == "reply":
            found("target-send-call", lambda: send_support.send_call(
                agents["target"], isolations["target"].transcripts(), shim, short["source"], answer))
            found("source-receipt", lambda: send_support.receipt(
                agents["source"], isolations["source"].transcripts(), short["target"], answer, since))
        own()
        for role in tools:
            # A long turn scrolls the banner away.
            support.wait(f"{role}'s turn to finish", ready(role, banner=False), support.timeout("response"))
        evidence["result"] = "passed"
    except BaseException as exc:
        evidence["result"] = "failed"
        evidence["error"] = support.redact(f"{type(exc).__name__}: {exc}")[:4000]
        for role, name in sessions.items():
            (tmp_path / f"failure-pane-{role}.txt").write_text(support.redact(tmux.CapturePane.scrollback(name)))
            (tmp_path / f"failure-screen-escapes-{role}.txt").write_text(repr(support.redact(screen(role, escapes=True))))
        raise
    finally:
        survivors = []

        def stop_sessions():
            own()
            failed = support.run_all(*(
                lambda role=role: cli("stop", short[role], seconds=support.timeout("control")) for role in sessions
            ))
            assert not failed, failed

        def stop_tmux():
            tmux.run("kill-server", timeout=10)

        def stop_processes():
            survivors.extend(support.reap(run))
            assert not survivors, f"processes survived cleanup: {survivors}"

        def verify_gone():
            support.wait("owned processes to exit", lambda: not any(map(support.alive, owned)), 10)
            assert not any(map(tmux.Session.has, sessions.values())), "a session survived"
            assert tmux.Session.list_all() == {}, "the private tmux server still has sessions"

        def remove_secrets():
            for isolation in isolations.values():
                isolation.remove_secrets()
            left = [p for i in isolations.values() for p in i.secrets if p.exists()]
            assert not left, f"copied auth remains: {left}"

        failed = support.run_all(stop_sessions, stop_tmux, stop_processes, verify_gone, remove_secrets)
        evidence["cleanup"] = {"result": failed or "clean", "owned_processes": len(owned), "survivors": survivors}
        evidence["seconds"] = round(time.monotonic() - began, 1)
        (tmp_path / "evidence.json").write_text(support.redact(json.dumps(evidence, indent=2)))
        print(f"\n{source}->{target} {case}: {evidence.get('result', 'failed')} in {evidence['seconds']}s; "
              f"evidence {tmp_path / 'evidence.json'}")
        if failed and evidence.get("result") == "passed":
            pytest.fail(f"cleanup failed: {failed}")
