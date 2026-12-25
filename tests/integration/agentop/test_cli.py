"""agentop service health: whether this machine's service answers as this version does."""

import http.server
import json
import socket
import socketserver
import subprocess
import sys
import threading
from contextlib import contextmanager

import pytest

from agentop import cli, ops
from agentop.core import (
    Sessions,
    past_session,
    records,
)
from agentop.harnesses import catalogue
from tests.support.core_sessions import started


def run_cli(tmp_path, *args):
    return subprocess.run([sys.executable, "-m", "agentop.cli", "--data-dir", str(tmp_path / "d"), *args],
                          capture_output=True, text=True, timeout=30, check=False)


def test_clear_is_a_core_command_using_the_isolated_data_dir(tmp_path):
    assert "clear" in run_cli(tmp_path, "--help").stdout
    result = run_cli(tmp_path, "clear", "nobody", "--project", "default")
    assert result.returncode == 1
    assert "I don't see an active session called 'nobody' in default" in result.stderr


def test_agentop_past_session_list_shows_only_agentops_ended_sessions(fake_agents, tmp_path, monkeypatch, capsys):
    import argparse
    import json

    from agentop import cli

    agent = started(tmp_path)
    records.upsert_session(agent.id, {"agent_session_id": "conv-1", "ai_title": "Tries the core"})
    monkeypatch.setattr(past_session.history, "last_active", lambda tool, conversation: 1000.0)
    Sessions.stop(agent.id)
    args = argparse.Namespace(json=False, project="default", limit=50)
    cli.cmd_past_list(args)
    out = capsys.readouterr().out
    assert "dev" in out and "Tries the core" in out
    cli.cmd_past_list(argparse.Namespace(**{**vars(args), "json": True}))
    [item] = json.loads(capsys.readouterr().out)
    assert (item["id"], item["conversation_id"]) == ("core-dev", "conv-1")


def test_every_refresh_command_asks_again(monkeypatch, capsys):
    from agentop import cli

    calls = []
    monkeypatch.setattr(catalogue, "refresh", lambda timeout=25.0: calls.append(timeout) or {"tools": {}})
    for _ in range(2):
        monkeypatch.setattr(sys, "argv", ["agentop", "harness-catalogue", "refresh", "--timeout", "5"])
        cli.main()
    assert calls == [5.0, 5.0]
    monkeypatch.setattr(sys, "argv", ["agentop", "harness-catalogue", "list", "--json"])
    cli.main()
    assert calls == [5.0, 5.0] and json.loads(capsys.readouterr().out.split("refresh\n")[-1]) == catalogue.load()


def _send_args(**fields):
    import argparse

    return argparse.Namespace(**{"target": "lead", "prompt": "done", "no_header": True, "project": "alpha",
                                 "json": False, **fields})


def test_agentop_send_types_directly_not_through_the_service(monkeypatch, capsys):
    from agentop import cli

    monkeypatch.setattr(cli, "_service_api", lambda *a, **k: pytest.fail("asked the service"))
    sent = []
    monkeypatch.setattr(ops, "send_prompt", lambda target, text, project=None, sender=None:
                        sent.append((target, text, project, sender)) or {"id": "C-1", "project": project, "display_name": "c"})
    cli.cmd_send(_send_args())
    assert sent == [("lead", "done", "alpha", None)]
    assert "Sent to C-1." in capsys.readouterr().out


def test_agentop_send_reports_a_name_that_means_several(monkeypatch, capsys):
    from agentop import cli
    from agentop.core import OpsError

    def several(*a, **k):
        raise OpsError("Several active sessions are called 'dev': dev-1, dev-2", matches=["dev-1", "dev-2"])

    monkeypatch.setattr(ops, "send_prompt", several)
    with pytest.raises(SystemExit):
        cli.cmd_send(_send_args())
    err = capsys.readouterr().err
    assert "Several active sessions" in err and "agentop list" not in err


@contextmanager
def serving(handler, server_type=http.server.HTTPServer):
    with server_type(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


@contextmanager
def answering(status, body=b'{"status":"ok"}', path="/api/v3/conn/health"):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code = status if self.path == path else 404
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body if code == 200 else b'{"detail":"Not Found"}')

        def log_message(self, *args):
            pass

    with serving(Handler) as port:
        yield port


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_this_versions_health_route_is_healthy():
    with answering(200) as port:
        assert cli.service_health("127.0.0.1", port, tls=False)[0] == cli.HEALTHY


def test_a_closed_port_is_not_answering():
    assert cli.service_health("127.0.0.1", free_port(), tls=False)[0] == cli.NOT_ANSWERING


def test_another_route_is_not_this_version():
    with answering(200, path="/api/v2/health") as port:
        code, message = cli.service_health("127.0.0.1", port, tls=False)
    assert code == cli.NOT_HEALTHY and "404" in message


def test_a_body_that_isnt_ok_is_not_healthy():
    with answering(200, body=b'{"status":"starting"}') as port:
        assert cli.service_health("127.0.0.1", port, tls=False)[0] == cli.NOT_HEALTHY


def test_something_that_isnt_http_is_not_healthy():
    requests = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(2)
            request = self.request.recv(4096)
            if request:
                requests.append(request)
                self.request.sendall(b"SSH-2.0-OpenSSH\r\n")

    with serving(Handler, socketserver.TCPServer) as port:
        assert cli.service_health("127.0.0.1", port, tls=False)[0] == cli.NOT_HEALTHY
    assert len(requests) == 1
    assert requests[0].startswith(b"GET /api/v3/conn/health HTTP/")


def run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["agentop", "service", "health", "--host", "127.0.0.1", *args])
    with pytest.raises(SystemExit) as exit_:
        cli.main()
    return exit_.value.code


def test_the_command_exits_with_the_code(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    with answering(200) as port:
        assert run(monkeypatch, "--port", str(port)) == cli.HEALTHY
    assert "healthy" in capsys.readouterr().out
    assert run(monkeypatch, "--port", str(free_port())) == cli.NOT_ANSWERING


def test_wait_keeps_asking_until_it_answers(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    answers = iter([(cli.NOT_ANSWERING, "no"), (cli.NOT_ANSWERING, "no"), (cli.HEALTHY, "yes")])
    monkeypatch.setattr(cli, "service_health", lambda *a, **k: next(answers))
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert run(monkeypatch, "--port", "1", "--wait", "5") == cli.HEALTHY


def test_a_failed_start_prints_its_reason_certainty_and_evidence(fake_agents, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["agentop", "start", "demo", "--tool", "brokenagent", "--cwd", str(tmp_path)])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 1
    err = capsys.readouterr().err
    assert "not installed" in err and "tool_missing (confirmed)" in err
    assert "Stages:" in err and "it stopped at agent" in err
    assert "Fix:     Install no-such-agent-binary" in err
    assert "Last lines of its pane:" in err and "no-such-agent-binary" in err.split("Last lines of its pane:")[1]
    record = next(r for r in records.load(closed=True)["sessions"].values() if r.get("display_name") == "demo")
    assert record["failure"]["reason"] == "tool_missing" and record["failure"]["confirmed"]


def test_start_failure_lines_skip_what_was_not_seen():
    lines = cli.start_failure_lines({"reason": "agent_not_seen", "confirmed": False, "why": "It may still appear.",
                                     "evidence": {"slow": [{"name": "zsh-compinit", "seconds": 0.4}]}})
    assert lines == ["  Reason:  agent_not_seen (uncertain): It may still appear."]
