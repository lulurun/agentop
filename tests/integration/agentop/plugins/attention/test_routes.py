import shutil

import pytest
from fastapi.testclient import TestClient

from agentop.api import create_app
from agentop.core.status import monitor as attention
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import DEFAULT_ROOT, PluginHost
from tests.support.fixtures import signed_in
from tests.support.service import AUTH, TOKEN, QuietStream


@pytest.fixture
def client(tmp_path):
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "attention", root / "attention")
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "home")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as test_client:
        yield test_client


def test_the_plugin_reports_its_state_and_cost(client):
    state = client.get("/api/v3/plugin/attention/state", headers=AUTH).json()
    assert state["waiting"] == {}
    assert state["quiet_seconds"] == attention.QUIET_SECONDS
    assert set(state["stats"]) == {"at", "sessions", "captured", "ms", "skipped"}


def test_turning_it_off_stops_it(client):
    assert client.post("/api/v3/plugin/attention/disable", headers=AUTH).json()["state"] == "disabled"
    assert client.get("/api/v3/plugin/attention/state", headers=AUTH).status_code == 404
