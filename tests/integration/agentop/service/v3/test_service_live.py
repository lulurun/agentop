import contextlib
import json
import socket
import time

import httpx
import psutil
import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from agentop.api import create_app
from agentop.core import records as registry
from agentop.core import tmux
from agentop.core.tmux import Session
from agentop.service.v3.common.instance import Config, Identity
from tests.support import live_service
from tests.support.live_service import read_until, run_service


@pytest.fixture
def service(fake_agents):
    with run_service() as live:
        yield live


def test_health_is_open_and_says_only_that_it_is_up(service):
    assert httpx.get(f"{service.base}/conn/health").json() == {"status": "ok"}
    # The same with a token: what the service is, and which version, is in /conn/info.
    assert service.http.get("/conn/health").json() == {"status": "ok"}


def test_service_says_what_it_is_to_a_client(service):
    body = service.http.get("/conn/info").json()
    assert body["api_version"] == 2 and body["name"] == service.ident.name and body["version"]
    assert "instance_id" not in body and "token" not in json.dumps(body)


@pytest.mark.parametrize("path", ["/conn/info", "/core/projects", "/core/projects/default/past_sessions", "/ui/dirs", "/auth/clients"])
def test_everything_else_needs_the_token(service, path):
    assert httpx.get(service.base + path).status_code == 401
    bad = {"Authorization": "Bearer wrong"}
    assert httpx.get(service.base + path, headers=bad).status_code == 401
    assert service.http.get(path).status_code == 200


def test_mutations_need_the_token(service):
    body = {"tool": "fakeagent", "name": "demo"}
    assert httpx.post(f"{service.base}/core/projects/default/sessions", json=body).status_code == 401
    assert httpx.post(f"{service.base}/auth/ticket", json={"purpose": "events"}).status_code == 401


def test_any_origin_works_with_the_token_and_only_then(service):
    origin = {"Origin": "https://anywhere.example"}
    assert httpx.get(f"{service.base}/core/projects", headers=origin).status_code == 401
    response = service.http.get("/core/projects", headers=origin)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in response.headers


def test_preflight_succeeds_without_a_token(service):
    response = httpx.options(
        f"{service.base}/core/projects/default/sessions",
        headers={
            "Origin": "https://anywhere.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code == 200


def test_foreign_page_can_read_health_but_no_session_data(service):
    service.create()
    response = httpx.get(f"{service.base}/core/projects/default/sessions", headers={"Origin": "https://evil.example"})
    assert response.status_code == 401 and "demo" not in response.text


def test_the_service_token_only_adds_a_client(service):
    assert httpx.get(f"{service.base}/core/projects", headers=service.service_auth).status_code == 401
    assert httpx.post(f"{service.base}/auth/ticket", json={"purpose": "events"}, headers=service.service_auth).status_code == 401
    response = httpx.post(f"{service.base}/auth", json={"name": "phone"}, headers=service.service_auth)
    body = response.json()
    assert response.status_code == 201 and body["ttl"] == 12 * 3600 and 0 < body["expires_in"] <= body["ttl"]
    assert body["token"] != service.ident.token
    # A client token can't add another client.
    assert httpx.post(f"{service.base}/auth", json={}, headers=service.headers).status_code == 401


def test_renewing_gives_a_new_token(service):
    renewed = service.http.post("/auth/renew").json()
    assert f"Bearer {renewed['token']}" != service.headers["Authorization"]
    fresh = {"Authorization": f"Bearer {renewed['token']}"}
    assert httpx.get(f"{service.base}/core/projects", headers=fresh).status_code == 200
    # The old one keeps working for a moment, for requests already on their way.
    assert service.http.get("/core/projects").status_code == 200


def test_clients_are_listed_and_revoked_one_at_a_time(service):
    other = service.sign_in("laptop")
    listed = service.http.get("/auth/clients").json()
    assert {c["name"] for c in listed} == {"test", "laptop"}
    assert [c["current"] for c in listed if c["name"] == "test"] == [True]
    laptop = next(c["id"] for c in listed if c["name"] == "laptop")
    assert service.http.delete(f"/auth/clients/{laptop}").status_code == 204
    assert httpx.get(f"{service.base}/core/projects", headers=other).status_code == 401
    assert service.http.get("/core/projects").status_code == 200
    assert service.http.delete(f"/auth/clients/{laptop}").status_code == 404


def test_a_client_can_ask_for_a_shorter_life_but_not_a_longer_one(service):
    short = httpx.post(f"{service.base}/auth", json={"ttl_seconds": 60}, headers=service.service_auth).json()
    assert short["expires_in"] <= 60
    long = httpx.post(f"{service.base}/auth", json={"ttl_seconds": 10**9}, headers=service.service_auth).json()
    assert long["expires_in"] <= 12 * 3600


def test_wrong_service_tokens_are_slowed_down(service):
    add = f"{service.base}/auth"
    codes = [httpx.post(add, json={}, headers={"Authorization": "Bearer wrong"}).status_code for _ in range(12)]
    assert codes[:10] == [401] * 10 and codes[-1] == 429
    # Clients already signed in carry on.
    assert service.http.get("/core/projects").status_code == 200


def test_revoking_a_client_closes_its_sockets(service, monkeypatch):
    from agentop.service.v3.common import sockets

    monkeypatch.setattr(sockets, "CLIENT_CHECK_SECONDS", 0.1)
    other = service.sign_in("tablet")
    ticket = httpx.post(f"{service.base}/auth/ticket", json={"purpose": "events"}, headers=other).json()["ticket"]
    tablet = next(c["id"] for c in service.http.get("/auth/clients").json() if c["name"] == "tablet")
    with connect(f"ws://127.0.0.1:{service.port}/api/v3/core/events?ticket={ticket}") as ws:
        ws.recv(timeout=5)  # the snapshot
        service.http.delete(f"/auth/clients/{tablet}")
        with pytest.raises(ConnectionClosed) as caught:
            while True:
                ws.recv(timeout=5)
    assert caught.value.rcvd.code == sockets.WS_SIGNED_OUT


def test_a_rotated_service_token_takes_effect_without_a_restart(service):
    old = service.service_auth["Authorization"]
    new = Identity.rotate_token().token
    add = f"{service.base}/auth"

    assert httpx.post(add, json={}, headers={"Authorization": old}).status_code == 401
    assert httpx.post(add, json={}, headers={"Authorization": f"Bearer {new}"}).status_code == 201
    # Clients signed in before the rotation stay signed in.
    assert service.http.get("/core/projects").status_code == 200
    assert Identity.load_or_create().instance_id == service.ident.instance_id


def test_a_service_given_its_identity_ignores_the_file(fake_agents):
    from fastapi.testclient import TestClient

    Identity.load_or_create()
    app = create_app(Config(), identity=Identity("fixed", "i", "box"))
    Identity.rotate_token()
    client = TestClient(app)
    response = client.post("/api/v3/auth", json={}, headers={"Authorization": "Bearer fixed"})
    assert response.status_code == 201
    assert client.get("/api/v3/core/projects", headers={"Authorization": f"Bearer {response.json()['token']}"}).status_code == 200


def test_the_old_dashboard_and_api_v2_are_gone(service):
    root = f"http://127.0.0.1:{service.port}"
    for path in ("/api/health", "/api/sessions", "/api/dialogues", "/api/v2/health", "/api/v2/sessions"):
        assert httpx.get(root + path).status_code == 404


@pytest.mark.parametrize(
    "path, location", [("/app", "./"), ("/app/", "../"), ("/app/assets/index.js", "../../assets/index.js")]
)
def test_the_apps_old_address_leads_to_the_new_one(service, path, location):
    response = httpx.get(f"http://127.0.0.1:{service.port}{path}", follow_redirects=False)
    assert response.status_code == 308 and response.headers["location"] == location


def test_a_start_answers_once_the_session_runs(service):
    created = service.create()
    assert created["id"].startswith("demo-") and created["pid"]
    running = service.wait_for(created["id"], "running")
    assert running["pid"] and running["attachable"]


def test_terminal_attaches_on_the_first_try(service):
    created = service.create()
    with service.terminal(created["id"]) as ws:
        read_until(ws, "fake agent ready")


def test_terminal_input_and_output(service):
    created = service.create()
    with service.terminal(created["id"]) as ws:
        read_until(ws, "fake agent ready")
        ws.send(b"hello-agent\r")
        read_until(ws, "got: hello-agent")


def test_terminal_starts_at_the_requested_size_and_resizes(service):
    created = service.create()
    with service.terminal(created["id"], cols=101, rows=33) as ws:
        read_until(ws, "fake agent ready")

        def size():
            return Session.first_pane(created["id"], "#{window_width}x#{window_height}")

        assert size().startswith("101x")
        ws.send(json.dumps({"type": "resize", "cols": 90, "rows": 30}))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not size().startswith("90x"):
            time.sleep(0.05)
        assert size().startswith("90x")


def test_bad_control_frames_are_ignored(service):
    created = service.create()
    with service.terminal(created["id"]) as ws:
        read_until(ws, "fake agent ready")
        for frame in ["not json", "[]", '{"type":"resize"}', '{"type":"resize","cols":"x","rows":1}']:
            ws.send(frame)
        ws.send(b"still-alive\r")
        read_until(ws, "got: still-alive")


def test_disconnecting_does_not_end_the_session(service):
    created = service.create()
    with service.terminal(created["id"]) as ws:
        read_until(ws, "fake agent ready")
    time.sleep(0.3)
    assert Session.has(created["id"])
    assert service.wait_for(created["id"], "running")


def test_missing_binary_ends_failed_with_the_terminal_available(service):
    refused = service.start(tool="brokenagent")
    assert refused.status_code == 409 and "not installed" in refused.json()["detail"]["message"]
    session_id = refused.json()["detail"]["tmux"]
    failed = service.wait_for(session_id, "failed")
    assert "not installed" in failed["error"] and failed["attachable"]
    with service.terminal(session_id) as ws:
        read_until(ws, "not found")


def test_a_failed_session_can_be_dismissed(service):
    session_id = service.start(tool="brokenagent").json()["detail"]["tmux"]
    service.wait_for(session_id, "failed")
    assert service.http.delete(f"/ui/sessions/{session_id}").status_code == 204
    assert not Session.has(session_id)
    service.wait_gone(session_id)


def test_the_tmux_session_closes_when_its_agent_quits(service):
    created = service.create()
    with service.terminal(created["id"]) as ws:
        read_until(ws, "fake agent ready")
        # Another window, busy, doesn't keep it open.
        assert tmux.run("new-window", "-d", "-t", tmux.pane_target(created["id"]), "sleep 60").returncode == 0
        Session.send_keys(created["id"], "C-d")
        read_until(ws, "session_ended")
    assert not Session.has(created["id"])
    service.wait_gone(created["id"])


def test_killed_tmux_session_disappears_and_tells_the_terminal(service):
    created = service.create()
    with service.terminal(created["id"]) as ws:
        read_until(ws, "fake agent ready")
        Session.kill(created["id"])
        read_until(ws, "session_ended")
    service.wait_gone(created["id"])
    assert service.http.get(f"/core/sessions/{created['id']}").status_code == 404


def test_session_created_outside_the_service_appears(service):
    from agentop import ops

    name = ops.start("fakeagent", "/tmp", "from-cli").name
    service.wait_for(name, "running")


def test_stop_only_acts_on_its_target(service):
    one = service.create(name="foo")
    two = service.create(name="bar")
    assert service.http.post(f"/core/sessions/{one['id']}/stop").status_code == 200
    assert not Session.has(one["id"])
    assert Session.has(two["id"])


def test_a_rename_and_a_description_leave_tmux_alone(service):
    created = service.create()
    assert service.http.post(f"/core/sessions/{created['id']}/rename", json={"name": "New"}).json()["display_name"] == "New"
    assert service.http.post(f"/ui/sessions/{created['id']}/description", json={"description": "D"}).json()["description"] == "D"
    assert Session.has(created["id"]), "renaming must not touch tmux"


@pytest.mark.parametrize(
    "body, fragment",
    [
        ({"tool": "nope", "name": "x"}, "Unknown tool"),
        ({"tool": "fakeagent", "name": "x", "work_dir": "/no/such/dir"}, "No such folder"),
        ({"tool": "fakeagent", "name": "a.b"}, "A session's name"),
        ({"tool": "fakeagent", "name": "a:b"}, "A session's name"),
        ({"tool": "fakeagent", "name": "-x"}, "A session's name"),
    ],
)
def test_bad_input_is_refused_at_once(service, body, fragment):
    response = service.http.post("/core/projects/default/sessions", json=body)
    assert response.status_code == 400 and fragment in response.text


def test_sessions_survive_a_service_restart(fake_agents):
    with run_service() as first:
        created = first.create()
        instance_id = first.ident.instance_id
    assert Session.has(created["id"])
    with run_service() as second:
        assert second.ident.instance_id == instance_id
        second.wait_for(created["id"], "running")
        with second.terminal(created["id"]) as ws:
            read_until(ws, "fake agent ready")


def test_restart_during_a_start_is_reported(fake_agents):
    registry.upsert_session("lost-1", {"managed": True, "status": "starting", "step": "waiting"})
    with run_service() as live:
        failed = live.wait_for("lost-1", "failed")
        assert "restart" in failed["error"]


def _resources():
    me = psutil.Process()
    return me.num_fds(), len(me.children())


def _zombies():
    found = set()
    for child in psutil.Process().children():
        with contextlib.suppress(psutil.NoSuchProcess):
            if child.status() == psutil.STATUS_ZOMBIE:
                found.add(child.pid)
    return found


def test_connect_cycles_leak_nothing(service):
    created = service.create()
    with service.terminal(created["id"]) as ws:
        read_until(ws, "fake agent ready")
    time.sleep(0.5)
    before_fds, before_children = _resources()

    for _ in range(100):
        with service.terminal(created["id"]) as ws:
            ws.recv(timeout=5)

    deadline = time.monotonic() + 5
    fds, children = _resources()
    # One sample for the wait and the checks: the service's scan has its own tmux child and pipes now and then.
    while time.monotonic() < deadline and (children > before_children or fds > before_fds + 5):
        time.sleep(0.02)
        fds, children = _resources()
    assert children <= before_children
    assert fds <= before_fds + 5
    # The service's scan runs tmux all the time, so a child may just have exited: a leaked zombie stays.
    zombies = _zombies()
    while zombies and time.monotonic() < deadline + 5:
        time.sleep(0.1)
        zombies &= _zombies()
    assert not zombies
    assert Session.list_all()[created["id"]] == 0


def test_flood_with_a_slow_client_stays_responsive_and_recovers(service):
    created = service.create()
    shell = tmux.pane_target(created["id"])
    assert tmux.run("new-window", "-t", shell, "sh").returncode == 0
    tmux.run("send-keys", "-t", shell, "yes flood-flood-flood-flood", "Enter")
    with service.terminal(created["id"]) as ws:
        for _ in range(3):
            ws.recv(timeout=5)
        time.sleep(1.0)  # not reading, so the bridge stalls

        started = time.monotonic()
        assert httpx.get(f"{service.base}/conn/health", timeout=5).status_code == 200
        assert time.monotonic() - started < 1.0

        tmux.run("send-keys", "-t", shell, "C-c")
        tmux.run("send-keys", "-t", shell, "clear; echo flood-is-over", "Enter")
        read_until(ws, "flood-is-over", timeout=15)


# run_service itself: its port is its own from the start, and nothing of it outlives the block.


def _listening(port):
    return [c for c in psutil.Process().net_connections("tcp") if c.status == psutil.CONN_LISTEN and c.laddr.port == port]


def _assert_free(port):
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


def test_the_port_cannot_be_taken_while_the_service_starts(monkeypatch):
    create_app = live_service.create_app

    def while_starting(settings, **kwargs):
        with socket.socket() as other, pytest.raises(OSError):
            other.bind(("127.0.0.1", settings.port))
        return create_app(settings, **kwargs)

    monkeypatch.setattr(live_service, "create_app", while_starting)
    with run_service() as live:
        assert _listening(live.port)
    assert not _listening(live.port)
    assert live.http.is_closed


@pytest.mark.parametrize("failing", ["create_app", "startup", "block"])
def test_a_failure_releases_the_port(monkeypatch, failing):
    ports = []
    create_app = live_service.create_app

    def noting(settings, **kwargs):
        ports.append(settings.port)
        if failing == "create_app":
            raise RuntimeError("broke off")
        return create_app(settings, **kwargs)

    monkeypatch.setattr(live_service, "create_app", noting)
    if failing == "startup":

        async def broken(self):
            raise RuntimeError("broke off")

        monkeypatch.setattr(live_service.SessionStream, "startup", broken)
    message = "did not start" if failing == "startup" else "broke off"
    with pytest.raises((RuntimeError, AssertionError), match=message), run_service():
        raise RuntimeError("broke off")
    assert not _listening(ports[0])
    if failing != "block":  # a served connection leaves the port in TIME_WAIT
        _assert_free(ports[0])
