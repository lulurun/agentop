"""Discover and send through the source terminal's bound client."""
import base64
import hashlib
import json
import os
import stat
import sys

from agentop import projects
from agentop.prompt import MAX_BYTES, MAX_CHARS, UNSAFE_CONTROL

from .client import submit
from .protocol import MAX_FRAME, frame

MESSAGES = {
    "ambiguous_connection": "Several saved connections have that name. Give them distinct aliases.",
    "ambiguous_target": "Several sessions match. Use PROJECT/NAME or an exact session ID.",
    "connection_not_found": "The bound client has no saved connection with that exact name.",
    "destination_signed_out": "The bound client's destination sign-in is missing, expired or revoked.",
    "destination_transport": "The destination must use HTTPS or loopback HTTP.",
    "destination_unavailable": "The destination API could not be reached or does not support this operation.",
    "discovery_unconfirmed": "The bridge did not return a discovery result.",
    "invalid_payload": "Expected a nonempty UTF-8 prompt within the size limit, using tabs and line breaks for formatting.",
    "no_bound_client": "Open the source terminal in a signed-in client with Remote bridge enabled.",
    "no_coordinator": "The destination project has no active Coordinator or Paxton.",
    "default_has_no_coordinator": "The default project has no Coordinator. Specify a session.",
    "project_not_found": "The destination project was not found.",
    "payload_too_large": "The serialized prompt exceeds the bridge's frame limit.",
    "file_unavailable": "Cannot read the source file, or it is not a regular file.",
    "source_bridge_unavailable": "The local Remote bridge service is unavailable.",
    "source_peer_credentials_unavailable": "Remote bridge requires Linux SO_PEERCRED or macOS LOCAL_PEERPID and LOCAL_PEERCRED.",
    "stale_target": "The resolved destination changed or exited before submission.",
    "target_not_found": "No destination session matched the exact name or ID.",
    "target_not_writable": "The destination session must be running, managed and writable.",
    "result_too_large": "The discovery result exceeds the bridge's limit. List a single connection.",
}


def register_cli(cli) -> None:
    root = cli.command("remote", run, help="Discover destinations and send prompts through your bound client")
    commands = root.add_subparsers(dest="operation", required=True)
    listing = commands.add_parser("list", help="List saved connections, or sessions and projects on one connection")
    listing.add_argument("--connection", help="Exact saved connection alias, or service name if it has no alias")
    send = commands.add_parser("send", help="Submit a prompt and press Enter in an exact destination")
    send.add_argument("--connection", required=True, help="Exact saved connection alias, or service name if it has no alias")
    target = send.add_mutually_exclusive_group(required=True)
    target.add_argument("--session", help="Exact name or ID, optionally qualified as PROJECT/NAME")
    target.add_argument("--project", help="Send to this project's active Coordinator or Paxton")
    source = send.add_mutually_exclusive_group(required=True)
    source.add_argument("--text", help="Inline prompt text")
    source.add_argument("--stdin", action="store_true", help="Read UTF-8 prompt text from standard input")
    source.add_argument("--file", help="Read a file on this host; binary files are sent as base64")
    for parser in (listing, send):
        parser.add_argument("--json", action="store_true", help="Show a structured result")


class InputError(Exception):
    pass


def _file_text(path: str) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise InputError("file_unavailable")
            data = source.read(MAX_BYTES + 1)
    except OSError:
        raise InputError("file_unavailable") from None
    if len(data) > MAX_BYTES:
        raise InputError("payload_too_large")
    try:
        text = data.decode("utf-8")
        if text.strip() and not UNSAFE_CONTROL.search(text):
            return text
    except UnicodeDecodeError:
        pass
    name = json.dumps(os.path.basename(path), ensure_ascii=True)
    encoded = base64.b64encode(data).decode("ascii")
    return (f"File content (encoding=base64)\nfilename={name}\n"
            f"bytes={len(data)}\nsha256={hashlib.sha256(data).hexdigest()}\n\n{encoded}")


def _payload(args) -> dict:
    payload = {"operation": args.operation}
    if args.connection is not None:
        if not args.connection:
            raise ValueError
        payload["connection"] = args.connection
    if args.operation == "list":
        return payload
    text = (_file_text(args.file) if args.file is not None else
            sys.stdin.buffer.read(MAX_BYTES + 1).decode("utf-8") if args.stdin else args.text)
    if len(text) > MAX_CHARS:
        raise InputError("payload_too_large" if args.file is not None else "invalid_payload")
    if not text.strip() or UNSAFE_CONTROL.search(text):
        raise ValueError
    if args.session:
        project, session = projects.split_target(args.session)
        payload.update(session=session, scope=project)
    elif args.project:
        payload["project"] = args.project
    else:
        raise ValueError
    payload["text"] = text
    # Destination metadata is unknown here; 4096 bytes covers its bounded JSON fields.
    destination_text = json.dumps(text, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if (len(destination_text) + 4096 > MAX_BYTES
            or len(frame({"request_id": "x" * 43, "payload": payload})) > MAX_FRAME):
        raise InputError("payload_too_large")
    return payload


def _print(result: dict) -> None:
    def quoted(value):
        return json.dumps(value)

    if target := result.get("target"):
        print(f"Connection {quoted(target['connection'])}")
        if target.get("session") and target.get("name"):
            print(f"Project {quoted(target.get('project'))}, session {quoted(target['name'])} ({quoted(target['session'])})")
        elif target.get("project"):
            print(f"Project {quoted(target['project'])}")
    status, reason = result["status"], result["reason"]
    if status == "listed":
        inventory = result["inventory"]
        if "connections" in inventory and not target:
            print("Saved connections")
            for name in inventory["connections"]:
                print(f"  {quoted(name)}")
        else:
            print("Projects")
            for name in inventory.get("projects", []):
                print(f"  {quoted(name)}")
            print("Writable sessions")
            for row in inventory.get("sessions", []):
                print(f"  {quoted(row['project'] + '/' + row['name'])} ({quoted(row['session'])})")
    elif status == "submitted":
        print("Submitted to terminal with Enter. Task completion is unverified.")
    elif status == "unknown":
        print(f"Outcome unknown ({quoted(reason)}). Inspect the destination before retrying.", file=sys.stderr)
    else:
        print(MESSAGES.get(reason, f"Request failed ({quoted(reason)})."), file=sys.stderr)
    for match in result.get("matches", []):
        print(quoted(match), file=sys.stderr)


def run(args) -> None:
    try:
        payload = _payload(args)
    except InputError as error:
        result = {"status": "failed", "reason": str(error)}
    except (OSError, ValueError):
        result = {"status": "failed", "reason": "invalid_payload"}
    else:
        result = submit(payload)
    if args.operation == "list" and result["status"] == "unknown":
        result.update(status="failed", reason="discovery_unconfirmed")
    if args.json:
        print(json.dumps(result))
    else:
        _print(result)
    if result["status"] in ("failed", "unknown"):
        sys.exit(2 if result["status"] == "unknown" else 1)
