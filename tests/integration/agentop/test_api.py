from types import SimpleNamespace

import pytest

from agentop import harnesses
from agentop.harnesses import catalogue
from agentop.harnesses.claude import ClaudeHarness


def serve_once(monkeypatch, refresh):
    """Run api.serve up to its listening, with refresh standing in for the catalogue's; what it did, in order."""
    from agentop import api
    from agentop.service.v3 import service_control

    done = []

    class Server:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            done.append("listen")

    import uvicorn

    monkeypatch.setattr(catalogue, "refresh", lambda *a, **k: done.append("refresh") or refresh())
    monkeypatch.setattr(harnesses, "prepare", lambda: done.append("prepare") or [ClaudeHarness()])
    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr(api, "create_app", lambda *a, **k: object())
    monkeypatch.setattr(service_control, "serving_here", lambda exit: None)
    monkeypatch.setattr(api.signal, "signal", lambda *a: None)
    api.serve(SimpleNamespace(is_loopback=True, tls=None, client_ttl_seconds=1, client_max_age_seconds=1, host="127.0.0.1",
                              port=0, tls_cert=None, tls_key=None))
    return done


def test_a_first_start_makes_the_catalogue_before_it_listens(monkeypatch, private_harness_catalogue):
    saved = private_harness_catalogue.read_text()
    private_harness_catalogue.unlink()
    assert serve_once(monkeypatch, lambda: private_harness_catalogue.write_text(saved)) == ["refresh", "prepare", "listen"]


def test_a_start_with_a_catalogue_asks_no_tool(monkeypatch):
    assert serve_once(monkeypatch, lambda: pytest.fail("the saved catalogue is enough")) == ["prepare", "listen"]


def test_pages_are_revalidated_and_hashed_assets_are_kept(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agentop.api import AppFiles

    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html>")
    (tmp_path / "assets" / "index-abc123.js").write_text("")
    web = FastAPI()
    web.mount("/", AppFiles(directory=str(tmp_path), html=True))
    client = TestClient(web)

    assert client.get("/").headers["cache-control"] == "no-cache"
    assert "immutable" in client.get("/assets/index-abc123.js").headers["cache-control"]
