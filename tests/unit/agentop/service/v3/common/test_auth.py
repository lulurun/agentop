import os
import stat

import pytest

from agentop.service.v3.common import auth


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
