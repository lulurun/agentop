import asyncio
import errno
import importlib
import os
import socket
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from agentop.service import local_peer


@pytest.fixture(params=["linux", "darwin"])
def peer_options(request, monkeypatch):
    platform = request.param
    monkeypatch.setattr(local_peer, "sys", SimpleNamespace(platform=platform))
    constants = {"AF_UNIX": socket.AF_UNIX, "SOL_SOCKET": socket.SOL_SOCKET}
    if platform == "linux":
        constants.update(SO_PEERCRED=17)
    monkeypatch.setattr(local_peer, "socket", SimpleNamespace(**constants))

    def responses(pid=123, uid=os.getuid(), version=0, groups=1):
        if platform == "linux":
            return [struct.pack("=iII", pid, uid, 1234)]
        return [struct.pack("=i", pid), struct.pack("=IIh2x16I", version, uid, groups, *range(16))]

    calls = [call(socket.SOL_SOCKET, 17, 13)] if platform == "linux" else [call(0, 2, 5), call(0, 1, 77)]
    return responses, calls


def test_credentials_decode_kernel_results(peer_options):
    responses, calls = peer_options
    connection = Mock()
    connection.getsockopt.side_effect = responses()

    assert local_peer.credentials(connection) == (123, os.getuid())
    assert connection.getsockopt.call_args_list == calls


@pytest.mark.parametrize("change", [lambda raw: raw[:-1], lambda raw: raw + b"x", lambda raw: 0])
def test_credentials_reject_malformed_result_from_each_option(peer_options, change):
    responses, _ = peer_options
    for index in range(len(responses())):
        values = responses()
        values[index] = change(values[index])
        connection = Mock()
        connection.getsockopt.side_effect = values
        with pytest.raises(PermissionError, match="Malformed"):
            local_peer.credentials(connection)


@pytest.mark.parametrize("identity", [{"pid": 0}, {"pid": -1}, {"uid": os.getuid() + 1}])
def test_invalid_identity_never_reaches_ancestry_check(peer_options, identity, monkeypatch):
    responses, _ = peer_options
    connection = Mock()
    connection.getsockopt.side_effect = responses(**identity)
    process = Mock()
    monkeypatch.setattr(local_peer.psutil, "Process", process)

    assert local_peer.source_terminal(connection) is None
    process.assert_not_called()


@pytest.mark.parametrize("peer_options", ["darwin"], indirect=True)
@pytest.mark.parametrize("invalid", [{"version": 1}, {"groups": -1}, {"groups": 0}, {"groups": 17}])
def test_darwin_rejects_invalid_xucred(peer_options, invalid):
    responses, _ = peer_options
    connection = Mock()
    connection.getsockopt.side_effect = responses(**invalid)
    with pytest.raises(PermissionError, match="Malformed macOS"):
        local_peer.credentials(connection)


def test_kernel_option_unavailable(peer_options):
    responses, _ = peer_options
    for index in range(len(responses())):
        values = responses()
        values[index] = OSError(errno.ENOPROTOOPT, "option unavailable")
        connection = Mock()
        connection.getsockopt.side_effect = values
        with pytest.raises(local_peer.PeerCredentialsUnavailable, match="option unavailable"):
            local_peer.credentials(connection)


@pytest.mark.parametrize("platform", ["linux", "freebsd"])
def test_unsupported_platform_or_missing_linux_option(platform, monkeypatch):
    monkeypatch.setattr(local_peer, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(local_peer, "socket", SimpleNamespace(AF_UNIX=socket.AF_UNIX))
    connection = Mock()
    with pytest.raises(local_peer.PeerCredentialsUnavailable, match=platform):
        local_peer.credentials(connection)
    connection.getsockopt.assert_not_called()


def test_ingress_fails_startup_if_darwin_kernel_option_is_unavailable(monkeypatch):
    ingress = importlib.import_module("agentop.plugins.remote-bridge.ingress")
    first, second = MagicMock(), MagicMock()
    first.getsockopt.side_effect = OSError(errno.ENOPROTOOPT, "option unavailable")
    monkeypatch.setattr(local_peer, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(local_peer, "socket", SimpleNamespace(
        AF_UNIX=socket.AF_UNIX,
        SOCK_STREAM=socket.SOCK_STREAM,
        socketpair=Mock(return_value=(first, second)),
    ))
    path = Mock()
    monkeypatch.setattr(ingress, "socket_path", path)

    with pytest.raises(RuntimeError, match="peer credentials on darwin: .*option unavailable"):
        asyncio.run(ingress.serve(Mock()))
    path.assert_not_called()


def test_cli_rejects_wrong_server_uid_before_reading_or_sending(peer_options, monkeypatch):
    responses, _ = peer_options
    client = importlib.import_module("agentop.plugins.remote-bridge.client")
    connection = Mock()
    connection.getsockopt.side_effect = responses(uid=os.getuid() + 1)
    sock = MagicMock()
    sock.return_value.__enter__.return_value = connection
    monkeypatch.setattr(client, "socket", SimpleNamespace(
        AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM, socket=sock
    ))

    assert client.submit({"text": "private"}) == {"status": "failed", "reason": "source_bridge_unavailable"}
    connection.makefile.assert_not_called()
    connection.sendall.assert_not_called()


def test_only_peer_and_pane_uids_are_needed_for_ancestry(monkeypatch):
    uid = os.getuid()
    pane = Mock(pid=42, **{"uids.return_value.real": uid})
    ancestor = Mock(pid=1, **{"uids.side_effect": local_peer.psutil.AccessDenied(1)})
    peer = Mock(pid=123, **{
        "uids.return_value.real": uid,
        "parents.return_value": [pane, ancestor],
        "is_running.return_value": True,
    })
    monkeypatch.setattr(local_peer, "credentials", lambda _: (123, uid))
    monkeypatch.setattr(local_peer.psutil, "Process", Mock(return_value=peer))
    monkeypatch.setattr(local_peer.tmux, "run", Mock(return_value=SimpleNamespace(
        returncode=0, stdout="source\t42\t0\n"
    )))

    assert local_peer.source_terminal(Mock()) == "source"
    ancestor.uids.assert_not_called()
    pane.uids.return_value.real = uid + 1
    assert local_peer.source_terminal(Mock()) is None


def test_native_peer_credentials_on_both_ends():
    local_peer.check_peer_credentials()
    child_code = """
import os, socket, sys
from agentop.service.local_peer import credentials

with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
    peer.settimeout(5)
    peer.connect(sys.argv[1])
    assert credentials(peer) == (int(sys.argv[2]), os.getuid())
    assert peer.recv(1) == b"x"
"""
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = f"{directory}/peer.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(5)
            listener.bind(path)
            listener.listen()
            with subprocess.Popen([sys.executable, "-c", child_code, path, str(os.getpid())]) as child:
                try:
                    accepted, _ = listener.accept()
                    with accepted:
                        assert local_peer.credentials(accepted) == (child.pid, os.getuid())
                        accepted.sendall(b"x")
                    assert child.wait(timeout=5) == 0
                finally:
                    if child.poll() is None:
                        child.kill()


def test_long_state_directory_uses_short_ingress_path(tmp_path, monkeypatch):
    protocol = importlib.import_module("agentop.plugins.remote-bridge.protocol")
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path.joinpath(*(["long-path"] * 15))))
    path = protocol.socket_path()
    assert path.parent.parent.as_posix() == "/tmp"
    assert len(os.fsencode(path)) < 104
