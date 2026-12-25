from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agentop.service.v3 import ops as v3_ops
from agentop.service.v3 import self_update
from tests.support.fixtures import signed_in
from tests.support.manager import systemctl

__all__ = ["systemctl"]


@pytest.fixture
def api(monkeypatch):
    """/api/v3 with its token check out of the way."""
    from agentop.api import create_api
    from agentop.service.v3 import Context
    from agentop.service.v3.common.instance import Config, Identity, Instance

    monkeypatch.setattr(v3_ops, "LIFECYCLE_DELAY_SECONDS", 0)
    ident = Identity(token="t", instance_id="i", name="box")
    ctx = Context(Instance(Config(), ident), SimpleNamespace(), clients=signed_in("t"))
    return TestClient(create_api(ctx), headers={"Authorization": "Bearer t"})


def test_there_is_no_start(api):
    assert api.post("/ops/start").status_code in (404, 405)


def test_a_process_that_is_not_agentop_serve_reports_no_capabilities_and_refuses(api, systemctl):
    assert api.get("/conn/info").json()["manager"] == "none"
    assert api.get("/conn/info").json()["capabilities"] == {"stop": False, "restart": False, "update": False}
    for path in ("/ops/restart", "/ops/stop", "/ops/update"):
        assert api.post(path).status_code == 409
    assert not any("restart" in call or "stop" in call for call in systemctl.calls())


def test_managed_restart_is_accepted_and_runs(api, systemctl):
    systemctl.pid.write_text(str(os.getpid()))
    info = api.get("/conn/info").json()
    assert info["manager"] == "systemd" and info["capabilities"]["restart"]
    def restarted():
        return any("restart --no-block" in call for call in systemctl.calls())

    with api:
        assert api.post("/ops/restart").status_code == 202
        # After the answer: the service has to stay up until it has run.
        deadline = time.monotonic() + 10
        while not restarted() and time.monotonic() < deadline:
            time.sleep(0.01)
    assert restarted()


@pytest.mark.parametrize("action", ["restart", "stop"])
def test_an_accepted_action_still_happens_when_the_service_shuts_down_at_once(systemctl, monkeypatch, action):
    from agentop.api import create_app
    from agentop.service.v3.common.instance import Config, Identity

    # Far past the shutdown: only finishing what was accepted can run it.
    monkeypatch.setattr(v3_ops, "LIFECYCLE_DELAY_SECONDS", 1)
    systemctl.pid.write_text(str(os.getpid()))
    app = create_app(Config(), Identity("t", "i", "box"), clients=signed_in("t"))
    with TestClient(app, headers={"Authorization": "Bearer t"}) as client:
        assert client.post(f"/api/v3/ops/{action}").status_code == 202
    assert any(f"{action} --no-block" in call for call in systemctl.calls())


def test_a_running_update_is_not_started_twice(api, systemctl, monkeypatch):
    systemctl.pid.write_text(str(os.getpid()))
    monkeypatch.setattr(self_update, "is_running", lambda: True)
    response = api.post("/ops/update")
    assert response.status_code == 409 and "already running" in response.json()["detail"]


def test_update_info_keeps_a_stable_shape(api, tmp_path, monkeypatch):
    monkeypatch.setattr(self_update, "available", lambda repo, update_from: dict.fromkeys(("current", "upstream", "behind", "check_error")))
    monkeypatch.setattr(self_update, "is_running", lambda: False)
    monkeypatch.setattr(self_update, "read_status", lambda: {"state": "done", "to_commit": "abc1234"})
    body = api.get("/ops/update").json()
    assert body["running"] is False and body["last_run"]["state"] == "done"


def test_version_says_what_runs_and_what_update_brings_in_one_form(api, monkeypatch):
    monkeypatch.setattr(self_update, "running_version", lambda repo, update_from: "a012345678")
    monkeypatch.setattr(self_update, "latest", lambda repo, update_from: {"latest": "b012345678", "checked_at": 1.0, "check_error": None})
    body = api.get("/ops/update").json()["version"]
    assert (body["update_from"], body["current"], body["latest"]) == ("main", "a012345678", "b012345678")
    assert "ui_build" in body
