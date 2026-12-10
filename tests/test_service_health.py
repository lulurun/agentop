"""agentop service health: whether this machine's service answers as this version does."""

import http.server
import socket
import socketserver
import sys
import threading
from contextlib import contextmanager

import pytest

from agentop import cli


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

