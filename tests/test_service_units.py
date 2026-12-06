import os
import stat

import pytest

from agentop.service.v3.common import auth
from agentop.service.v3.common.instance import Config, Identity, parse_duration
from agentop.core.tracker import merge_sessions
from agentop.service.store import _default_name

NOW = 1000.0


def scan_row(name, tmux=None, **kw):
    return {"name": name, "tool": "claude", "pid": 1, "cwd": "/w", "managed": True, "tmux": tmux, **kw}


def test_running_row_from_scan_and_tmux():
    rows = merge_sessions(
        [scan_row("a-1", {"session": "a-1"}, runtime_seconds=10)],
        {"a-1": 2},
        {"a-1": {"managed": True, "display_name": "a", "created_at": 5.0}},
        {},
        {"a-1": {"ai_title": "Title"}},
        NOW,
    )
    row = rows["a-1"]
    assert row["status"] == "running" and row["attachable"] and row["managed"]
    assert row["display_name"] == "a" and row["ai_title"] == "Title"
    assert row["tmux"] == {"session": "a-1", "clients": 2} and row["created_at"] == 5.0


def test_tmux_alive_without_process_is_exited():
    rows = merge_sessions([], {"a-1": 0}, {"a-1": {"managed": True, "status": "running"}}, {}, {}, NOW)
    assert rows["a-1"]["status"] == "exited" and rows["a-1"]["attachable"]


def test_human_input_policy_is_metadata_without_blocking_agent_delivery():
    record = {"managed": True, "human_input": "guarded", "human_input_notice": "Talk to Paxton"}
    row = merge_sessions([scan_row("fox", {"session": "fox"})], {"fox": 0}, {"fox": record}, {}, {}, NOW)["fox"]
    assert row["human_input"] == "guarded" and row["human_input_notice"] == "Talk to Paxton"
    assert not row["readonly"]


def test_tmux_gone_without_process_is_removed():
    assert merge_sessions([], {}, {"a-1": {"managed": True, "status": "running"}}, {}, {}, NOW) == {}


def test_a_stranger_tmux_session_is_not_listed():
    assert merge_sessions([], {"mine": 0}, {}, {}, {}, NOW) == {}


def test_failed_stays_with_or_without_tmux():
    record = {"status": "failed", "error": "boom"}
    with_tmux = merge_sessions([], {"a-1": 0}, {"a-1": record}, {}, {}, NOW)["a-1"]
    without = merge_sessions([], {}, {"a-1": record}, {}, {}, NOW)["a-1"]
    assert with_tmux["status"] == "failed" and with_tmux["attachable"] and with_tmux["error"] == "boom"
    assert without["status"] == "failed" and not without["attachable"]


def test_starting_wins_even_once_the_process_is_visible():
    rows = merge_sessions(
        [scan_row("a-1", {"session": "a-1"})], {"a-1": 0}, {}, {"a-1": {"step": "confirming"}}, {}, NOW
    )
    assert rows["a-1"]["status"] == "starting" and rows["a-1"]["step"] == "confirming"


def test_starting_before_tmux_exists():
    rows = merge_sessions([], {}, {}, {"a-1": {"step": "creating", "tool": "claude"}}, {}, NOW)
    assert rows["a-1"]["status"] == "starting" and not rows["a-1"]["attachable"]


def test_external_process_outside_tmux_is_not_attachable():
    row = merge_sessions([scan_row("claude-9", managed=False)], {}, {}, {}, {}, NOW)["claude-9"]
    assert row["status"] == "running" and not row["attachable"] and not row["managed"]


def test_external_tmux_session_can_differ_from_the_id():
    row = merge_sessions([scan_row("claude-9", {"session": "work"}, managed=False)], {"work": 1}, {}, {}, {}, NOW)
    assert row["claude-9"]["tmux"] == {"session": "work", "clients": 1}


@pytest.mark.parametrize(
    "cwd, expected",
    [("/home/me/my.project", "my-project"), ("/", "session"), ("/a/" + "x" * 50, "x" * 32), ("/a/日本語", "session")],
)
def test_default_name(cwd, expected):
    assert _default_name(cwd) == expected


def test_ticket_is_single_use():
    tickets = auth.TicketStore()
    ticket = tickets.issue("events", "c1")
    assert tickets.consume(ticket, "events") == "c1"
    assert tickets.consume(ticket, "events") is None


def test_ticket_expires():
    now = [0.0]
    tickets = auth.TicketStore(clock=lambda: now[0])
    ticket = tickets.issue("events", "c1")
    now[0] = auth.TICKET_TTL_SECONDS + 1
    assert not tickets.consume(ticket, "events")


def test_ticket_for_the_wrong_scope_fails_and_is_spent():
    tickets = auth.TicketStore()
    ticket = tickets.issue(auth.terminal_scope("a"), "c1")
    assert not tickets.consume(ticket, auth.terminal_scope("b"))
    assert not tickets.consume(ticket, auth.terminal_scope("a"))


@pytest.mark.parametrize("ticket", [None, "", "made-up"])
def test_unknown_ticket(ticket):
    assert not auth.TicketStore().consume(ticket, "events")


@pytest.mark.parametrize(
    "header, expected",
    [("Bearer good", True), ("bearer good", True), ("Bearer bad", False), ("good", False), ("", False), (None, False)],
)
def test_bearer_matches(header, expected):
    assert auth.bearer_matches(header, "good") is expected


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def test_a_client_token_expires_unless_renewed(tmp_path):
    clock = Clock()
    store = auth.ClientStore(tmp_path / "clients.json", clock=clock)
    client, token = store.add("phone", ttl=3600, max_age=None)
    assert store.authenticate(token).id == client.id
    clock.now += 3000
    renewed, new = store.renew(client.id, ttl=3600)
    assert new != token and renewed.expires_at == clock.now + 3600
    clock.now += 3000  # past the first token's own expiry
    assert store.authenticate(new).id == client.id
    clock.now += 601
    assert store.authenticate(new) is None
    assert store.list() == []


def test_a_replaced_token_works_for_a_short_grace_once_the_new_one_is_used(tmp_path):
    clock = Clock()
    store = auth.ClientStore(tmp_path / "clients.json", clock=clock)
    client, old = store.add("phone", ttl=3600, max_age=None)
    _, new = store.renew(client.id, ttl=3600, used=old)
    clock.now += auth.RENEW_GRACE_SECONDS * 10
    assert store.authenticate(old) is not None  # the new one hasn't been seen yet
    assert store.authenticate(new) is not None
    clock.now += auth.RENEW_GRACE_SECONDS - 1
    assert store.authenticate(old) is not None
    clock.now += 2
    assert store.authenticate(old) is None
    # Also after a restart: the first use of the new token is saved.
    assert auth.ClientStore(tmp_path / "clients.json", clock=clock).authenticate(old) is None


def test_a_client_that_lost_the_renewal_reply_goes_on_with_its_old_token(tmp_path):
    clock = Clock()
    store = auth.ClientStore(tmp_path / "clients.json", clock=clock)
    client, old = store.add("phone", ttl=3600, max_age=None)
    store.renew(client.id, ttl=3600, used=old)  # the reply never arrives
    clock.now += 3000
    assert store.authenticate(old) is not None
    _, new = store.renew(client.id, ttl=3600, used=old)
    assert store.authenticate(new) is not None


def test_a_late_renewal_with_a_replaced_token_keeps_the_token_in_use(tmp_path):
    clock = Clock()
    store = auth.ClientStore(tmp_path / "clients.json", clock=clock)
    client, first = store.add("phone", ttl=3600, max_age=None)
    _, second = store.renew(client.id, ttl=3600, used=first)
    assert store.authenticate(second) is not None
    # Another tab still holds the first token, within its grace, and renews with it.
    _, third = store.renew(client.id, ttl=3600, used=first)
    assert store.authenticate(second) is not None
    assert store.authenticate(third) is not None
    clock.now += auth.RENEW_GRACE_SECONDS + 1
    assert store.authenticate(first) is None and store.authenticate(second) is None


def test_renewal_never_goes_past_the_maximum_age(tmp_path):
    clock = Clock()
    store = auth.ClientStore(tmp_path / "clients.json", clock=clock)
    client, _ = store.add("phone", ttl=3600, max_age=5000)
    clock.now += 3000
    renewed, _ = store.renew(client.id, ttl=3600)
    assert renewed.expires_at == client.created_at + 5000


def test_clients_are_kept_hashed_privately_and_shared_with_the_cli(tmp_path):
    path = tmp_path / "clients.json"
    service = auth.ClientStore(path)
    client, token = service.add("phone", ttl=3600, max_age=None)
    text = path.read_text()
    assert token not in text and client.id in text
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    # A restarted service still knows the client.
    assert auth.ClientStore(path).authenticate(token).id == client.id
    # The CLI revokes in the file, and the running service notices.
    os.utime(path, ns=(0, 0))  # mtime changes even within the same tick
    assert auth.ClientStore(path).revoke(client.id)
    assert service.authenticate(token) is None and not service.is_active(client.id)


def test_too_many_wrong_service_tokens_block_adding_for_a_while():
    clock = Clock()
    store = auth.ClientStore(clock=clock)
    for _ in range(auth.ADD_FAILURES_ALLOWED):
        assert not store.add_blocked()
        store.add_failed()
    assert store.add_blocked()
    clock.now += auth.ADD_FAILURE_WINDOW_SECONDS + 1
    assert not store.add_blocked()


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


def test_serve_refuses_plain_http_on_a_non_loopback_address(monkeypatch):
    from agentop.service import app

    monkeypatch.setattr(app.host, "prepare", lambda: pytest.fail("should refuse before preparing the host"))
    with pytest.raises(SystemExit):
        app.serve(Config(host="0.0.0.0"))


def test_generated_api_schema_is_current():
    """If this fails, run `npm run gen:api` in ui/ and commit the result."""
    from pathlib import Path

    from agentop.service.openapi import render

    assert (Path(__file__).parent.parent / "ui/openapi.json").read_text() == render()


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["--host", "10.0.0.5"], "http://10.0.0.5:9775#token=secret"),
        (["--url", "http://203.0.113.9:7700/agentop/"], "http://203.0.113.9:7700/agentop#token=secret"),
    ],
)
def test_connect_info_can_name_a_proxy_path(argv, expected, monkeypatch, capsys):
    from types import SimpleNamespace

    from agentop import cli

    monkeypatch.setattr(Config, "load", staticmethod(lambda: SimpleNamespace(tls=False, host="127.0.0.1", port=9775)))
    monkeypatch.setattr(Identity, "load_or_create", staticmethod(lambda: SimpleNamespace(token="secret")))
    args = SimpleNamespace(host=None, url=None)
    setattr(args, argv[0].removeprefix("--"), argv[1])
    cli.cmd_service_connect_info(args)
    assert capsys.readouterr().out.strip() == expected


def test_pages_are_revalidated_and_hashed_assets_are_kept(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agentop.service.app import AppFiles

    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html>")
    (tmp_path / "assets" / "index-abc123.js").write_text("")
    web = FastAPI()
    web.mount("/", AppFiles(directory=str(tmp_path), html=True))
    client = TestClient(web)

    assert client.get("/").headers["cache-control"] == "no-cache"
    assert "immutable" in client.get("/assets/index-abc123.js").headers["cache-control"]


def test_started_commit_stays_when_the_checkout_moves(monkeypatch):
    from agentop.service.api import admin

    monkeypatch.setattr(admin, "_started", {})
    monkeypatch.setattr(admin, "_git_commit", lambda: "aaaaaaa")
    assert admin.started_commit() == "aaaaaaa"
    monkeypatch.setattr(admin, "_git_commit", lambda: "bbbbbbb")
    assert admin.started_commit() == "aaaaaaa"


def test_service_status_shows_the_ref_and_commit_not_the_package_version(monkeypatch, capsys):
    from types import SimpleNamespace

    from agentop import cli

    info = {"name": "host", "version": "2.5.0", "ref": "main", "commit": "a6cf512", "manager": "systemd"}
    monkeypatch.setattr(cli, "_service_api", lambda *a, **k: (200, info))
    cli.cmd_service_status(SimpleNamespace())
    assert "version main (a6cf512)" in capsys.readouterr().out
