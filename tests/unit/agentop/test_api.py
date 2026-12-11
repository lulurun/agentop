import pytest

from agentop.service.v3.common.instance import Config


def test_serve_refuses_plain_http_on_a_non_loopback_address(monkeypatch):
    from agentop import api

    monkeypatch.setattr(api.harnesses, "prepare", lambda: pytest.fail("should refuse before preparing the host"))
    with pytest.raises(SystemExit):
        api.serve(Config(host="0.0.0.0"))
