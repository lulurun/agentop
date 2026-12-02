"""Source-side remote file payloads."""
import argparse
import base64
import hashlib
import importlib
import json
import os

import pytest

cli = importlib.import_module("agentop.plugins.remote-bridge.cli")
protocol = importlib.import_module("agentop.plugins.remote-bridge.protocol")


def payload(path, **changes):
    values = {"operation": "send", "connection": "Desk", "session": "work/build", "project": None,
              "stdin": False, "text": None, "file": str(path)}
    values.update(changes)
    return cli._payload(argparse.Namespace(**values))


def envelope(text):
    header, encoded = text.split("\n\n", 1)
    lines = header.splitlines()
    assert lines[0] == "File content (encoding=base64)"
    fields = dict(line.split("=", 1) for line in lines[1:])
    data = base64.b64decode(encoded, validate=True)
    assert int(fields["bytes"]) == len(data)
    assert fields["sha256"] == hashlib.sha256(data).hexdigest()
    return fields, data


def test_unicode_and_metacharacters_are_literal(tmp_path):
    path = tmp_path / "$(touch nope);`foo`.txt"
    data = "日本語 🧪\r\n\t$(touch nope); `cmd` | $HOME\n"
    path.write_bytes(data.encode())
    assert payload(path)["text"] == data
    assert not (tmp_path / "nope").exists()


@pytest.mark.parametrize("data", [b"", b" \n", b"\xff\xfeabc", bytes(range(256)), b"hello\x1b[201~"])
def test_envelope_round_trip_and_escaped_filename(tmp_path, data):
    path = tmp_path / 'bad\nfilename"$(touch nope)'
    path.write_bytes(data)
    text = payload(path)["text"]
    fields, decoded = envelope(text)
    assert decoded == data
    assert json.loads(fields["filename"]) == path.name
    assert "\nfilename=\"bad\\nfilename" in text
    assert not (tmp_path / "nope").exists()


def test_size_boundaries_and_serialized_frame(tmp_path):
    path = tmp_path / "large"
    path.write_text("🧪" * 100_000)
    result = payload(path)
    assert len(result["text"]) == 100_000
    assert len(protocol.frame({"request_id": "x" * 43, "payload": result})) <= protocol.MAX_FRAME
    path.write_text("🧪" * 100_001)
    with pytest.raises(cli.InputError, match="payload_too_large"):
        payload(path)
    path.write_bytes(b"\x00" * 74_850)
    assert len(payload(path)["text"]) <= 100_000
    path.write_bytes(b"\x00" * 75_000)
    with pytest.raises(cli.InputError, match="payload_too_large"):
        payload(path)
    path.write_text("x")
    with pytest.raises(cli.InputError, match="payload_too_large"):
        payload(path, connection='"' * (protocol.MAX_FRAME // 2))
    path.write_bytes(b"x" * (cli.MAX_BYTES + 1))
    with pytest.raises(cli.InputError, match="payload_too_large"):
        payload(path)


def test_missing_and_nonregular_are_safe(tmp_path):
    for path in (tmp_path / "secret-missing", tmp_path):
        with pytest.raises(cli.InputError, match="^file_unavailable$"):
            payload(path)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(cli.InputError, match="^file_unavailable$"):
        payload(fifo)


def test_unreadable_file_is_safe(tmp_path, monkeypatch):
    def denied(*args):
        raise PermissionError("sensitive path and content")
    monkeypatch.setattr(cli.os, "open", denied)
    with pytest.raises(cli.InputError, match="^file_unavailable$"):
        payload(tmp_path / "private")


def test_serialized_destination_overhead_is_reserved(tmp_path, monkeypatch):
    path = tmp_path / "data"
    path.write_text('"' * 100)
    monkeypatch.setattr(cli, "MAX_BYTES", 4298)
    assert payload(path)["text"] == '"' * 100
    monkeypatch.setattr(cli, "MAX_BYTES", 4297)
    with pytest.raises(cli.InputError, match="payload_too_large"):
        payload(path)


def test_file_failures_do_not_submit_or_expose_path(tmp_path, monkeypatch, capsys):
    def never_submit(_):
        pytest.fail("invalid input was submitted")
    monkeypatch.setattr(cli, "submit", never_submit)
    args = argparse.Namespace(operation="send", connection="Desk", session=None, project="work",
                              stdin=False, text=None, file=str(tmp_path / "sensitive-name"), json=True)
    with pytest.raises(SystemExit) as result:
        cli.run(args)
    assert result.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"status": "failed", "reason": "file_unavailable"}


@pytest.mark.parametrize("other", [["--text", "hello"], ["--stdin"]])
def test_file_source_is_exclusive(other, capsys):
    parser = argparse.ArgumentParser()

    class Commands:
        def command(self, name, run, help):
            return parser

    cli.register_cli(Commands())
    with pytest.raises(SystemExit):
        parser.parse_args(["send", "--connection", "Desk", "--project", "work", "--file", "data", *other])
    assert "not allowed with argument" in capsys.readouterr().err
