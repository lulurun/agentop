import socket
import threading
import time
from contextlib import contextmanager

import httpx
import uvicorn
from websockets.sync.client import connect

from agentop.api import create_app
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.stream import SessionStream


class LiveService:
    def __init__(self, port, stream):
        self.port = port
        self.stream = stream
        self.base = f"http://127.0.0.1:{port}/api/v3"
        self.ident = Identity.load_or_create()
        self.service_auth = {"Authorization": f"Bearer {self.ident.token}"}
        self.headers = self.sign_in()
        self.http = httpx.Client(base_url=self.base, headers=self.headers, timeout=10)

    def sign_in(self, name="test", **body):
        response = httpx.post(f"{self.base}/auth", json={"name": name, **body}, headers=self.service_auth)
        assert response.status_code == 201, response.text
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def ticket(self, purpose="events", session_id=None):
        body = {"purpose": purpose, "session_id": session_id}
        return self.http.post("/auth/ticket", json=body).json()["ticket"]

    def events(self):
        return connect(f"ws://127.0.0.1:{self.port}/api/v3/core/events?ticket={self.ticket()}")

    def terminal(self, session_id, cols=80, rows=24):
        ticket = self.ticket("terminal", session_id)
        url = f"ws://127.0.0.1:{self.port}/api/v3/core/sessions/{session_id}/terminal"
        return connect(f"{url}?ticket={ticket}&cols={cols}&rows={rows}")

    def start(self, tool="fakeagent", name="demo", work_dir="/tmp", project="default"):
        """POST /core/projects/{project}/sessions: the response, which comes once the tool is up."""
        return self.http.post(f"/core/projects/{project}/sessions", json={"tool": tool, "name": name, "work_dir": work_dir})

    def create(self, tool="fakeagent", name="demo", cwd="/tmp"):
        response = self.start(tool, name, cwd)
        assert response.status_code == 201, response.text
        return response.json()

    def row(self, session_id):
        """The session's row, as the events socket publishes it."""
        return self.stream.get(session_id)

    def wait_for(self, session_id, status, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = self.row(session_id)
            if row and row["status"] == status:
                return row
            time.sleep(0.05)
        raise AssertionError(f"{session_id} never became {status}: {self.row(session_id)}")

    def wait_gone(self, session_id, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.row(session_id) is not None:
            time.sleep(0.05)
        assert self.row(session_id) is None


@contextmanager
def run_service(settings=None):
    # Bound here and handed to uvicorn, so nothing else can take the port in between.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        settings = settings or Config(port=port)
        stream = SessionStream(tick_seconds=0.1)
        app = create_app(settings, stream=stream)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        live = None
        try:
            while not server.started:
                assert thread.is_alive() and not server.should_exit, "the service did not start"
                time.sleep(0.01)
            live = LiveService(port, stream)
            yield live
        finally:
            if live is not None:
                live.http.close()
            server.should_exit = True
            thread.join(10)


def read_until(ws, text, timeout=5.0):
    needle = text.encode()
    tail = b""  # only the end is kept: a flood delivers tens of megabytes
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            frame = ws.recv(timeout=0.2)
        except TimeoutError:
            continue
        tail = (tail + (frame if isinstance(frame, bytes) else frame.encode()))[-4096:]
        if needle in tail:
            return
    raise AssertionError(f"{text!r} not seen in {tail[-500:]!r}")
