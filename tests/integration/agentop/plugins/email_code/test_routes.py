import os
import re
import shutil

import pytest
from fastapi.testclient import TestClient

from agentop import plugin
from agentop.api import create_app
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import PluginHost
from tests.support.fake_smtp import FakeSmtp
from tests.support.fixtures import signed_in
from tests.support.service import QuietStream

TOKEN = "test-token"


AUTH = {"Authorization": f"Bearer {TOKEN}"}


BASE = "/api/v3/plugin/email_code"


@pytest.fixture
def smtp():
    with FakeSmtp() as server:
        yield server


@pytest.fixture
def home(tmp_path, smtp):
    root = tmp_path / "plugins"
    shutil.copytree(plugin.DEFAULT_ROOT / "email_code", root / "email_code")
    data = tmp_path / "home"
    config = data / "plugins" / "email_code" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'to = "me@example.com"\nsmtp_host = "127.0.0.1"\nsmtp_port = {smtp.port}\nsmtp_security = "none"\n')
    os.chmod(config, 0o600)
    (data / "state").mkdir()
    (data / "state" / "plugins.json").write_text('{"email_code": {"enabled": true}}')
    return root, data, config


@pytest.fixture
def client(home):
    root, data, _ = home
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=data)
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as c:
        yield c


def code_in(mail) -> str:
    return re.search(r"\b(\d{6})\b", mail["Subject"])[1]


def test_it_is_a_login_method_once_enabled(client):
    assert {"id": "email_code", "name": "Email code"} in client.get("/api/v3/auth/methods").json()


def test_a_mailed_code_signs_in_an_ordinary_client(client, smtp):
    sent = client.post(f"{BASE}/send", json={"name": "Chrome on Android"})
    assert sent.status_code == 200
    body = sent.json()
    assert set(body) == {"request", "expires_in"} and body["expires_in"] == 600
    [mail] = smtp.mails
    assert mail["To"] == "me@example.com" and "Chrome on Android" in mail.get_content()
    signed = client.post(f"{BASE}/auth", json={"request": body["request"], "code": code_in(mail), "name": "Chrome on Android"})
    assert signed.status_code == 200
    mine = {"Authorization": f"Bearer {signed.json()['token']}"}
    assert client.get("/api/v3/core/projects", headers=mine).status_code == 200
    listed = client.get("/api/v3/auth/clients", headers=mine).json()
    assert [c["name"] for c in listed if c["current"]] == ["Chrome on Android"]
    # Single use.
    again = client.post(f"{BASE}/auth", json={"request": body["request"], "code": code_in(mail)})
    assert again.status_code == 401


def test_a_code_works_only_with_the_request_that_asked_for_it(client, smtp):
    client.post(f"{BASE}/send", json={})
    code = code_in(smtp.mails[0])
    assert client.post(f"{BASE}/auth", json={"request": "someone-else", "code": code}).status_code == 401


def test_five_wrong_codes_end_the_request(client, smtp):
    request = client.post(f"{BASE}/send", json={}).json()["request"]
    code = code_in(smtp.mails[0])
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        assert client.post(f"{BASE}/auth", json={"request": request, "code": wrong}).status_code == 401
    assert client.post(f"{BASE}/auth", json={"request": request, "code": code}).status_code == 401


def test_asking_again_at_once_is_refused_and_sends_nothing(client, smtp):
    assert client.post(f"{BASE}/send", json={}).status_code == 200
    again = client.post(f"{BASE}/send", json={})
    assert again.status_code == 429 and int(again.headers["Retry-After"]) > 0
    assert len(smtp.mails) == 1


def test_not_set_up_says_so_and_nothing_more(client, home):
    home[2].unlink()
    response = client.post(f"{BASE}/send", json={})
    assert response.status_code == 503 and "me@example.com" not in response.text


def test_a_mail_that_cant_be_sent_says_so_without_details(client, home):
    home[2].write_text('to = "me@example.com"\nsmtp_host = "127.0.0.1"\nsmtp_port = 1\nsmtp_security = "none"\n')
    response = client.post(f"{BASE}/send", json={})
    assert response.status_code == 502 and "127.0.0.1" not in response.text
    # A failed send doesn't leave a code to guess.
    assert client.post(f"{BASE}/auth", json={"request": "x", "code": "123456"}).status_code == 401


def test_turned_off_it_is_no_way_in(client):
    client.post("/api/v3/plugin/email_code/disable", headers=AUTH)
    assert client.post(f"{BASE}/send", json={}).status_code == 404
    assert [m["id"] for m in client.get("/api/v3/auth/methods").json()] == ["token"]


def test_v3_sends_a_code_and_signs_in_with_it(client, smtp):
    sent = client.post("/api/v3/plugin/email_code/send", json={"name": "phone"})
    assert sent.status_code == 200
    code = code_in(smtp.mails[-1])
    signed = client.post("/api/v3/plugin/email_code/auth", json={"request": sent.json()["request"], "code": code, "name": "phone"})
    assert signed.status_code == 200
    assert client.get("/api/v3/plugin/list", headers={"Authorization": f"Bearer {signed.json()['token']}"}).status_code == 200
