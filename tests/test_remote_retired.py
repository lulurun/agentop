"""The retired Remote Bridge has no executable service or CLI surface."""
from fastapi.testclient import TestClient

from agentop.service.api.context import Context
from agentop.service.config import Settings
from agentop.service.identity import Identity
from agentop.service.routes import create_v2_app
from agentop.service.store import SessionStore
from tests.conftest import signed_in


def test_old_remote_routes_are_absent():
    ctx = Context(Settings(), Identity("service", "iid", "test"), SessionStore(), clients=signed_in("test"))
    with TestClient(create_v2_app(ctx)) as client:
        headers = {"Authorization": "Bearer test"}
        for method, path in [
            ("GET", "/projects/example/prompt-target"),
            ("POST", "/sessions/example/submit-prompt/request"),
            ("POST", "/plugins/remote-bridge/sessions/example/attach"),
            ("POST", "/plugins/remote-bridge/sessions/example/claim"),
        ]:
            assert client.request(method, path, headers=headers, json={}).status_code == 404


def test_old_bridge_plugin_is_absent():
    from agentop import plugin_manifest

    assert not (plugin_manifest.DEFAULT_ROOT / "remote-bridge" / "plugin.toml").exists()
