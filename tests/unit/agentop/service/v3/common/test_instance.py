from __future__ import annotations

import os
import stat

import pytest

from agentop.service.v3.common.instance import Config, Identity, parse_duration
from tests.support.history import DAY


def test_history_window_setting(monkeypatch):
    assert Config().history_window_seconds == 30 * DAY
    assert Config(history_window="7d").history_window_seconds == 7 * DAY
    with pytest.raises(ValueError):
        _ = Config(history_window="none").history_window_seconds


def test_update_from_must_be_main_or_release():
    from agentop.service.v3.common.instance import Config

    with pytest.raises(ValueError, match="update_from"):
        Config(update_from="nightly")


@pytest.mark.parametrize(
    "value, seconds",
    [("12h", 43200), ("30m", 1800), ("30d", 2592000), ("90", 90), (90, 90), ("1.5h", 5400), ("0", None), (0, None), ("none", None)],
)
def test_parse_duration(value, seconds):
    assert parse_duration(value) == seconds


@pytest.mark.parametrize("value", ["soon", "-5", "12x"])
def test_parse_duration_refuses_nonsense(value):
    with pytest.raises(ValueError):
        parse_duration(value)


def test_client_ttl_has_a_floor():
    assert Config().client_ttl_seconds == 12 * 3600
    with pytest.raises(ValueError):
        Config(client_ttl="10s").client_ttl_seconds


def test_identity_is_private_and_stable(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    first = Identity.load_or_create()
    assert stat.S_IMODE(os.stat(Identity.path()).st_mode) == 0o600
    assert Identity.load_or_create() == first


def test_rotate_keeps_the_instance_id(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    first = Identity.load_or_create()
    rotated = Identity.rotate_token()
    assert rotated.token != first.token and rotated.instance_id == first.instance_id


def test_config_file_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('host = "0.0.0.0"\nport = 1234\nunknown = 1\n')
    settings = Config.load(port=None, name="box")
    assert (settings.host, settings.port, settings.name) == ("0.0.0.0", 1234, "box")
    assert not settings.is_loopback


@pytest.mark.parametrize("host, expected", [("127.0.0.1", True), ("localhost", True), ("::1", True), ("0.0.0.0", False)])
def test_is_loopback(host, expected):
    assert Config(host=host).is_loopback is expected
