"""/api/v3 sockets end to end: tickets from /auth/ticket, /core/events and /core/sessions/{id}/terminal."""

import json

import httpx
import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from tests.test_service_live import read_until, run_service


class V3:
    def __init__(self, live):
        self.live = live
        self.base = f"http://127.0.0.1:{live.port}/api/v3"
        self.ws = f"ws://127.0.0.1:{live.port}/api/v3"
        signed = httpx.post(f"{self.base}/auth", json={"name": "v3"}, headers=live.service_auth)
        assert signed.status_code == 201, signed.text
        self.headers = {"Authorization": f"Bearer {signed.json()['token']}"}

    def ticket(self, purpose="events", session_id=None, headers=None):
        response = httpx.post(f"{self.base}/auth/ticket", json={"purpose": purpose, "session_id": session_id}, headers=headers or self.headers)
        assert response.status_code == 200, response.text
        return response.json()["ticket"]

    def events(self, ticket=None):
        return connect(f"{self.ws}/core/events?ticket={self.ticket() if ticket is None else ticket}")

    def terminal(self, session_id, cols=80, rows=24, ticket=None):
        ticket = ticket or self.ticket("terminal", session_id)
        return connect(f"{self.ws}/core/sessions/{session_id}/terminal?ticket={ticket}&cols={cols}&rows={rows}")

    def running(self, name="demo"):
        created = self.live.create(name=name)
        self.live.wait_for(created["id"], "running")
        return created["id"]


@pytest.fixture
def v3(fake_agents):
    with run_service() as live:
        yield V3(live)


def closed_with(ws) -> int:
    with pytest.raises(ConnectionClosed) as caught:
        while True:
            ws.recv(timeout=5)
    return caught.value.rcvd.code


def test_a_ticket_needs_a_client_token_and_a_terminal_one_its_session(v3):
    body = {"purpose": "events"}
    assert httpx.post(f"{v3.base}/auth/ticket", json=body).status_code == 401
    assert httpx.post(f"{v3.base}/auth/ticket", json=body, headers=v3.live.service_auth).status_code == 401
    assert httpx.post(f"{v3.base}/auth/ticket", json={"purpose": "terminal"}, headers=v3.headers).status_code == 400


@pytest.mark.parametrize("ticket", ["", "made-up"])
def test_events_reject_a_bad_ticket(v3, ticket):
    with v3.events(ticket) as ws:
        assert closed_with(ws) == 4401


def test_events_start_with_a_snapshot_and_a_ticket_works_once(v3):
    ticket = v3.ticket()
    with v3.events(ticket) as ws:
        assert json.loads(ws.recv(timeout=2))["type"] == "snapshot"
    with v3.events(ticket) as ws:
        assert closed_with(ws) == 4401


def test_events_follow_a_session_to_running(v3):
    with v3.events() as ws:
        assert json.loads(ws.recv(timeout=2))["type"] == "snapshot"
        session = v3.running()
        while True:
            event = json.loads(ws.recv(timeout=5))
            if event["type"] == "session.upserted" and event["session"]["id"] == session and event["session"]["status"] == "running":
                break


def test_a_v2_ticket_opens_a_v3_socket(v3):
    """Tickets are the service's, shared by both versions."""
    ticket = v3.live.ticket()
    with v3.events(ticket) as ws:
        assert json.loads(ws.recv(timeout=2))["type"] == "snapshot"


def test_terminal_ticket_is_bound_to_one_session(v3):
    first, other = v3.running("one"), v3.running("two")
    with v3.terminal(other, ticket=v3.ticket("terminal", first)) as ws:
        assert closed_with(ws) == 4401


def test_terminal_for_a_missing_session_closes_4404(v3):
    with v3.terminal("no-such-session") as ws:
        assert closed_with(ws) == 4404


def test_terminal_input_output_and_resize(v3):
    from agentop.core.tmux import Session

    session = v3.running()
    with v3.terminal(session, cols=101, rows=33) as ws:
        read_until(ws, "fake agent ready")
        assert Session.list_panes(session, "#{window_width}")[0] == "101"
        ws.send(b"hello-agent\r")
        read_until(ws, "got: hello-agent")
        ws.send(json.dumps({"type": "input", "id": "one", "data": "typed\r"}))
        read_until(ws, '"input-ack"')
        read_until(ws, "got: typed")


def test_signing_out_closes_the_clients_sockets(v3, monkeypatch):
    from agentop.service.v3.common import sockets

    monkeypatch.setattr(sockets, "CLIENT_CHECK_SECONDS", 0.1)
    with v3.events() as ws:
        ws.recv(timeout=5)  # the snapshot
        assert httpx.post(f"{v3.base}/ops/signout", headers=v3.headers).status_code == 200
        assert closed_with(ws) == sockets.WS_SIGNED_OUT


def test_events_send_only_the_topics_subscribed_to(v3):
    with connect(f"{v3.ws}/core/events?ticket={v3.ticket()}&topics=plugin") as ws:
        with pytest.raises(TimeoutError):
            ws.recv(timeout=0.5)
        ws.send(json.dumps({"type": "subscribe", "topics": ["session", "plugin"]}))
        assert json.loads(ws.recv(timeout=2))["type"] == "snapshot"
