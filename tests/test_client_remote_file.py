import base64
import hashlib
import importlib
import json

import pytest
from agentop.client_call import CallError

remote = importlib.import_module("agentop.plugins.remote-send.cli")


def test_file_content_preserves_unicode_and_binary_metadata(tmp_path):
    path = tmp_path / 'literal\n$(do-not-run).txt'
    text = "日本語 🧪\n$HOME `literal`\r\n"
    path.write_text(text)
    assert remote.file_text(path) == text
    data = bytes(range(256))
    path.write_bytes(data)
    header, encoded = remote.file_text(path).split("\n\n", 1)
    fields = dict(line.split("=", 1) for line in header.splitlines()[1:])
    assert base64.b64decode(encoded) == data
    assert json.loads(fields["filename"]) == path.name
    assert fields["sha256"] == hashlib.sha256(data).hexdigest()
    assert int(fields["bytes"]) == len(data)


def test_source_file_errors_and_size_limit_fail_before_request(tmp_path):
    with pytest.raises(CallError, match="Cannot read"):
        remote.file_text(tmp_path / "absent")
    path = tmp_path / "large"
    path.write_bytes(b"x" * (512 * 1024 + 1))
    with pytest.raises(CallError, match="too large"):
        remote.file_text(path)


def test_stdin_keeps_crlf_and_rejects_nontext_before_sending(monkeypatch):
    import argparse
    import io

    args = argparse.Namespace(file=None, stdin=True, text=None, session="Worker", connection="Desk", where="Sessions", project=None)
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO("日本語\r\nnext\n".encode())))
    assert remote.payload(args)[0] == "日本語\r\nnext\n"
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"\xff")))
    with pytest.raises(CallError, match="UTF-8"):
        remote.payload(args)
