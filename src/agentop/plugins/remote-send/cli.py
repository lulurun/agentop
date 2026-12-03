from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

from agentop.client_call import CallError, call, emit
from agentop.prompt import MAX_BYTES, MAX_CHARS, UNSAFE_CONTROL


def file_text(path: Path) -> str:
    try:
        with path.open("rb") as source:
            data = source.read(MAX_BYTES + 1)
    except OSError as error:
        raise CallError(f"Cannot read source file: {error.strerror}") from None
    if len(data) > MAX_BYTES:
        raise CallError("Source file is too large")
    try:
        text = data.decode("utf-8")
        if text.strip() and not UNSAFE_CONTROL.search(text):
            return text
    except UnicodeDecodeError:
        pass
    return (f"File content (encoding=base64)\nfilename={json.dumps(path.name, ensure_ascii=True)}\n"
            f"bytes={len(data)}\nsha256={hashlib.sha256(data).hexdigest()}\n\n{base64.b64encode(data).decode('ascii')}")


def payload(args) -> list:
    if args.file:
        text = file_text(Path(args.file))
    elif args.stdin:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise CallError("Source stdin is too large")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise CallError("Prompt stdin must be UTF-8 text; use --file for binary content") from None
    else:
        text = args.text
    if not text or not text.strip() or len(text) > MAX_CHARS or UNSAFE_CONTROL.search(text):
        raise CallError("Prompt is empty, contains unsafe controls, or exceeds the input limit")
    scope = {"where": args.where}
    if args.project:
        scope["project"] = args.project
    return [text, args.session, args.connection, scope]


def command(args):
    try:
        if args.operation == "list":
            method, arguments = ("getSessions", [args.connection]) if args.connection else ("getHosts", [])
        elif args.operation == "get":
            method = "getSession"
            scope = {"where": args.where}
            if args.project:
                scope["project"] = args.project
            arguments = [args.connection, args.session, scope]
        else:
            method, arguments = "plugin.remote_send", payload(args)
        result = call(method, arguments, args.service)
    except (CallError, ValueError) as error:
        result = {"status": "failed", "reason": str(error)}
    emit(result, args.json)


def register_cli(cli):
    parser = cli.command("remote", command, help="Ask the attached client to find or send to a registered session")
    sub = parser.add_subparsers(dest="operation", required=True)
    for operation in ("list", "get", "send"):
        entry = sub.add_parser(operation)
        entry.add_argument("--connection", required=operation != "list")
        entry.add_argument("--service", help="Own source service loopback URL (defaults to source config)")
        entry.add_argument("--json", action="store_true")
        if operation != "list":
            entry.add_argument("--session", required=True, help="Exact registered session name")
            entry.add_argument("--where", default="Sessions", help="Exact UI scope prefix")
            entry.add_argument("--project", help="Exact project or dialogue ID within that scope")
        if operation == "send":
            content = entry.add_mutually_exclusive_group(required=True)
            content.add_argument("--text")
            content.add_argument("--stdin", action="store_true")
            content.add_argument("--file", help="Read content from this source host")
