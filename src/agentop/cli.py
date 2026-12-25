#!/usr/bin/env python3
"""agentop: the command line. Commands are described in docs/0_08_cli.md and by `agentop <command> --help`."""

import argparse
import json
import os
import sys
import time
from pathlib import Path


def _ops():
    try:
        from agentop import ops

        return ops
    except ImportError as exc:
        print(f"Error: cannot import agentop package: {exc}", file=sys.stderr)
        print("Run agentop from the repo root directory.", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Formatting helpers (presentation only)
# ---------------------------------------------------------------------------


def _fmt_runtime(sec):
    if not sec:
        return "—"
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h {(sec % 3600) // 60}m"
    return f"{sec // 86400}d {(sec % 86400) // 3600}h"


def _fmt_tokens(usage):
    if not usage:
        return "—"
    total = sum(
        usage.get(k, 0)
        for k in (
            "input_tokens",
            "output_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
    )
    if not total:
        return "—"
    if total < 1_000:
        return str(total)
    if total < 1_000_000:
        return f"{total / 1_000:.0f}K"
    return f"{total / 1_000_000:.1f}M"


def _shorten(path):
    if not path:
        return "—"
    home = os.path.expanduser("~")
    start = len(home)
    return "~" + path[start:] if path.startswith(home) else path


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_list(args):
    sessions = _ops().get_sessions()

    if args.json:
        print(json.dumps(sessions, indent=2, default=str))
        return

    if not sessions:
        print("No agent sessions detected.")
        return

    col = "{:<36} {:<8} {:<8} {:<8} {:<9} {:<8} {:<7} {}"
    print(col.format("SESSION", "TOOL", "STATUS", "PID", "RUNTIME", "MEM", "TOKENS", "CWD"))
    print("─" * 110)
    for s in sessions:
        status = s.get("claude_status") or s.get("status") or "—"
        pid = str(s.get("pid") or "—")
        runtime = _fmt_runtime(s.get("runtime_seconds"))
        mem = f"{s['memory_mb']}MB" if s.get("memory_mb") else "—"
        tokens = _fmt_tokens(s.get("token_usage"))
        cwd = _shorten(s.get("cwd"))
        name = f"{s['project']}/{s['display_name']}" if s.get("managed") else f"[external] {s['name']}"
        print(col.format(name, s.get("tool", "?"), status, pid, runtime, mem, tokens, cwd))
        if s.get("ai_title"):
            print(f"  └─ {s['ai_title']}")


def _own_project(args) -> str:
    """--project, or else the project of the session this runs in, or else the default one."""
    if args.project:
        return args.project
    here = _ops().current_session()
    return here[1] if here else "default"


def _fail(exc) -> None:
    """Print an OpsError the way every core command does, and exit 1."""
    from agentop.core import SessionNotFound
    from agentop.core import StartFailed

    print(f"Error: {exc}", file=sys.stderr)
    if isinstance(exc, StartFailed):
        for line in start_failure_lines(exc.record()):
            print(line, file=sys.stderr)
    if isinstance(exc, StartFailed) and exc.name:
        print(f"The tmux session was kept: tmux attach-session -t {exc.name}", file=sys.stderr)
    elif isinstance(exc, SessionNotFound):
        print("Run 'agentop list' to see the active sessions.", file=sys.stderr)
    sys.exit(1)


def start_failure_lines(failure: dict) -> list[str]:
    """A failed start's reason, certainty and evidence, as the CLI prints them."""
    evidence = failure.get("evidence") or {}
    certainty = "confirmed" if failure.get("confirmed") else "uncertain"
    lines = [f"  Reason:  {failure.get('reason')} ({certainty}): {failure.get('why')}"]
    if seconds := evidence.get("seconds"):
        stages = ", ".join(f"{stage} {spent:g}s" for stage, spent in seconds.items())
        lines.append(f"  Stages:  {stages}; it stopped at {evidence.get('stage')}")
    if slow := [row for row in evidence.get("slow") or () if row["seconds"] >= 1]:
        lines.append("  Slow:    " + ", ".join(f"{row['name']} ({row['seconds']:g}s)" for row in slow))
    for remedy in evidence.get("remedies") or ():
        lines.append(f"  Fix:     {remedy}")
    if screen := evidence.get("screen"):
        lines.append("  Last lines of its pane:")
        lines.extend(f"    {line}" for line in screen[-8:])
    return lines


def _run(args, op, *op_args, **op_kwargs):
    """Call a core operation; with --json print what it returned, as the API's /core route answers. Exits 1 on OpsError."""
    from agentop.core import OpsError

    try:
        result = op(*op_args, **op_kwargs)
    except OpsError as exc:
        _fail(exc)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, default=str))
        return None
    return result


def cmd_start(args):
    cwd = os.path.expanduser(args.cwd) if args.cwd else None
    project = _own_project(args)
    if args.prompt == "-":
        args.prompt = sys.stdin.read()
    if not args.json:
        print(f"Starting {args.tool} session '{args.session_name}' in {cwd or 'the project folder'}, project {project} …")
        if args.prompt:
            print("It gets its first prompt once it is up …")
    started = _run(args, _ops().start_session, project, args.tool, args.session_name, work_dir=cwd, model=args.model,
                   prompt=args.prompt, remote_control=not args.no_remote_control)
    if started is None:
        return
    print(f"Started:  {started['id']}")
    print(f"  PID:    {started['pid']}")
    print(f"  Tool:   {started['tool']}")
    if started["model"]:
        print(f"  Model:  {started['model']}")
    print(f"  CWD:    {started['work_dir']}")
    print(f"  Attach: tmux attach-session -t {started['tmux']}")


def _past_line(p: dict) -> str:
    from datetime import datetime

    title = p["title"] or "—"
    title = title[:39] + ("…" if len(title) > 39 else "")
    last = datetime.fromtimestamp(p["last_active"]).strftime("%Y-%m-%d %H:%M") if p["last_active"] else "—"
    return f"{p['display_name'][:24]:<24} {p['tool']:<12} {title:<40} {last:<18} {p['id']}"


def cmd_past_list(args):
    found = _run(args, _ops().list_past_sessions, _own_project(args))
    if found is None:
        return
    if not found:
        print("No past sessions.")
        return
    print(f"{'NAME':<24} {'TOOL':<12} {'TITLE':<40} {'LAST ACTIVE':<18} ID")
    for p in found[: args.limit]:
        print(_past_line(p))


def cmd_past_show(args):
    found = _run(args, _ops().get_past_session, args.session, _own_project(args))
    if found is None:
        return
    print(f"Past session: {_session_line(found)}  ({found['id']})")
    print(f"  Tool:   {found['tool']}  conversation {found['conversation_id']}")
    print(f"  Title:  {found['title'] or '—'}")
    print(f"  CWD:    {found['work_dir']}")
    if found["description"]:
        print(f"  About:  {found['description']}")
    print(f"  Holds:  {json.dumps(found['stats'], default=str)}")


def cmd_past_conversation(args):
    found = _run(args, _ops().past_session_conversation, args.session, _own_project(args), last=args.last)
    if found is None:
        return
    shown = len(found["messages"])
    print(f"{found['id']}: the last {shown} of {found['total']} messages" if shown < found["total"] else f"{found['id']}: {shown} messages")
    for m in found["messages"]:
        print(f"\n[{m['role']}]\n{m['text']}")


def cmd_past_resume(args):
    found = _run(args, _ops().resume_past_session, args.session, _own_project(args), name=args.name)
    if found is not None:
        print(f"Resumed as {_session_line(found)}  ({found['id']})")
        print(f"  Attach: tmux attach-session -t {found['tmux']}")


def cmd_past_delete(args):
    found = _run(args, _ops().delete_past_session, args.session, _own_project(args))
    if found is not None:
        print(f"Deleted {_session_line(found)}'s conversation {found['conversation_id']}")


def cmd_rename(args):
    found = _run(args, _ops().rename_session, args.session, args.new_name, _own_project(args))
    if found is not None:
        print(f"Renamed to {_session_line(found)}  ({found['id']})")


def _session_line(info: dict) -> str:
    return f"{info['project']}/{info['display_name']}"


def cmd_show(args):
    found = _run(args, _ops().get_session, args.session, _own_project(args))
    if found is None:
        return
    print(f"Session:  {_session_line(found)}  ({found['id']})")
    print(f"  Tool:   {found['tool']}{' (' + found['model'] + ')' if found['model'] else ''}")
    print(f"  PID:    {found['pid'] or '—'}")
    print(f"  CWD:    {found['work_dir']}")
    if found["description"]:
        print(f"  About:  {found['description']}")
    if found["readonly"]:
        print("  Read-only: people only watch it")
    print(f"  Attach: tmux attach-session -t {found['tmux']}")


def cmd_state(args):
    from datetime import datetime

    found = _run(args, _ops().session_state, args.session, _own_project(args))
    if found is None:
        return
    since = datetime.fromtimestamp(found["since"]).strftime("%H:%M:%S") if found["since"] else "—"
    print(f"{found['state']} since {since} ({found['detail'] or found['state']}, from {found['source']})")


def cmd_stop(args):
    if not args.json:
        print(f"Stopping '{args.name}' …")
    result = _run(args, _ops().stop_session, args.name, _own_project(args))
    if result is None:
        return
    if result["detached"]:
        print("  Stopping this session from a process of its own.")
        return
    if result["sent_exit"]:
        print("  Sent /exit to agent.")
    if result["forced"]:
        print("  The agent didn't exit in time, so its tmux session was killed.")
    elif result["tmux_killed"]:
        print("  Tmux session killed.")
    print("Done.")


def cmd_clear(args):
    here = _ops().current_session()
    name = args.name or (here[0] if here else None)
    if name is None:
        _fail("Name a session: this isn't running in one")
    if args.then is not None and not args.after_turn:
        _fail("--then goes with --after-turn")
    if args.after_turn:
        then = sys.stdin.read() if args.then == "-" else args.then
        planned = _run(args, _ops().clear_after_turn, name, _own_project(args), then=then)
        if planned is not None:
            prompt = ", then sent the prompt" if then else ""
            own = " End your turn now." if here and planned["id"] == here[0] else ""
            print(f"{planned['id']} will be cleared when its turn ends{prompt}.{own}")
        return
    cleared = _run(args, _ops().clear_session, name, _own_project(args))
    if cleared is not None:
        print(f"Sent the clear command to {cleared['id']}.")


def cmd_send(args):
    text = sys.stdin.read() if args.prompt in (None, "-") else args.prompt
    from agentop.core import Sessions

    here = _ops().current_session()
    sender = None if args.no_header else (f"{here[1]}/{here[2]}" if here else Sessions.current_id())
    project = _own_project(args)
    # Not through the service: the typing lock already keeps this from interleaving with the Input bar's prompts.
    sent = _run(args, _ops().send_prompt, args.target, text, project, sender=sender)
    if sent is not None:
        print(f"Sent to {sent['id']}.")
        print(f"  Watch:  tmux attach-session -t {sent['id']}")


def _project_line(info: dict) -> str:
    return f"{info['name']} ({info['owner'] or '—'}): {_shorten(info['dir'])}"


def cmd_project_list(args):
    found = _run(args, _ops().list_projects)
    if found is None:
        return
    live = _ops().get_sessions(with_meta=False)
    col = "{:<40} {:<14} {:<9} {}"
    print(col.format("PROJECT", "OWNER", "SESSIONS", "FOLDER"))
    for p in found:
        count = sum(1 for s in live if s.get("project") == p["name"])
        print(col.format(p["name"], p["owner"] or "—", count, _shorten(p["dir"])))


def cmd_project_show(args):
    found = _run(args, _ops().get_project, args.name or _own_project(args))
    if found is None:
        return
    print(f"Project: {found['name']} ({found['owner'] or '—'})")
    print(f"Folder:  {found['dir']}")


def cmd_project_sessions(args):
    found = _run(args, _ops().project_sessions, args.name or _own_project(args))
    if found is None:
        return
    if not found:
        print("No running sessions.")
    for s in found:
        extra = ", read-only" if s["readonly"] else ""
        print(f"  {s['display_name']:<24} {s['tool']:<12} {s['id']}{extra}  {_shorten(s['work_dir'])}")


def cmd_project_create(args):
    found = _run(args, _ops().create_project, args.name)
    if found is not None:
        print(f"Project {found['name']}: {found['dir']}")


def cmd_project_close(args):
    closed = _run(args, _ops().close_project, args.name)
    if closed is None:
        return
    print(f"Closed {closed['name']}; its folder is kept: {closed['dir']}")
    for stopped in closed["stopped"]:
        print(f"  Stopped {stopped}")


# ---------------------------------------------------------------------------
# Service commands
# ---------------------------------------------------------------------------


def cmd_harness_catalogue(args):
    from agentop.harnesses import catalogue

    if args.harness_catalogue_command == "refresh":
        data = catalogue.refresh(timeout=args.timeout)
    else:
        data = catalogue.load()
    if args.json:
        print(json.dumps(data, indent=2))
        return
    tools = data.get("tools") or {}
    if not tools:
        print("No harness catalogue yet: run agentop serve, or agentop harness-catalogue refresh")
        return
    print(f"{catalogue.path()}, refreshed {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(data.get('refreshed_at') or 0))}")
    for name, found in tools.items():
        head = f"{name}: {found.get('status')}"
        if found.get("version"):
            head += f", {found['version']}"
        if found.get("source"):
            head += f", from {found['source']}"
        if found.get("stale"):
            head += ", kept from the last good refresh"
        print(head)
        if found.get("error"):
            print(f"  error: {found['error']}")
        if found.get("default_model"):
            print(f"  default: {found['default_model']}")
        for model in found.get("models") or []:
            aliases = f" (also {', '.join(model['aliases'])})" if model.get("aliases") else ""
            print(f"  {model['id']:32} {model['tier']:9} {model['label']}{aliases}")
    if args.harness_catalogue_command == "refresh" and any(f.get("status") == catalogue.ERROR for f in tools.values()):
        sys.exit(1)


def cmd_serve(args):
    from agentop import api
    from agentop.service.v3.common.instance import Config

    api.serve(
        Config.load(
            host=args.host,
            port=args.port,
            name=args.name,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
            update_from=args.update_from,
        )
    )


def cmd_service_token(args):
    from agentop.service.v3.common import auth
    from agentop.service.v3.common.instance import Identity

    if args.rotate:
        print(Identity.rotate_token().token)
        if args.revoke_clients:
            count = auth.ClientStore(auth.clients_path()).revoke_all()
            print(f"Rotated, and signed out {count} client(s). Each needs the new token to sign in again.", file=sys.stderr)
        else:
            print(
                "Rotated. The old token can no longer add a client. Clients already signed in stay signed in; "
                "add --revoke-clients to sign them out too.",
                file=sys.stderr,
            )
    else:
        print(Identity.load_or_create().token)


def _ago(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def cmd_service_clients(args):
    import time

    from agentop.service.v3.common import auth

    store = auth.ClientStore(auth.clients_path())
    if args.revoke_all:
        print(f"Signed out {store.revoke_all()} client(s).")
        return
    if args.revoke:
        if not store.revoke(args.revoke):
            print(f"Error: no client {args.revoke}", file=sys.stderr)
            sys.exit(1)
        print(f"Signed out {args.revoke}. Its open terminals close within seconds.")
        return
    clients = store.list()
    if not clients:
        print("No clients are signed in.")
        return
    now = time.time()
    col = "{:<14} {:<32} {:>8} {:>10} {:>10}"
    print(col.format("ID", "NAME", "ADDED", "LAST SEEN", "EXPIRES IN"))
    for c in clients:
        print(col.format(c.id, c.name[:32], _ago(now - c.created_at), _ago(now - c.last_seen), _ago(c.expires_at - now)))


def cmd_open(args):
    import webbrowser

    from agentop.service.v3.common.instance import Config, Identity

    config = Config.load()
    scheme = "https" if config.tls else "http"
    host = "127.0.0.1" if config.host in ("0.0.0.0", "::") else config.host
    url = f"{scheme}://{host}:{config.port}/#token={Identity.load_or_create().token}"
    if not webbrowser.open(url):
        print(url)


# The CLI signs in for one command, so its client expires almost at once.
CLI_CLIENT_TTL_SECONDS = 60


def _service_api(config, method, path, body=None, timeout=10):
    """Ask the service on this machine. Returns None if it didn't answer, (503, …) if it stopped part way.

    The service token only adds a client, so the CLI adds a short-lived one
    with it first, and makes the request with that client's token.
    """
    import json
    import ssl
    import urllib.error
    import urllib.request

    from agentop.service.v3.common.instance import Identity

    scheme = "https" if config.tls else "http"
    host = "127.0.0.1" if config.host in ("0.0.0.0", "::") else config.host
    base = f"{scheme}://{host}:{config.port}/api/v3"
    # Its own certificate may be self-signed, and this is the service on this machine.
    context = ssl._create_unverified_context() if config.tls else None

    def call(method, path, token, body=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(f"{base}{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.load(exc)
            except ValueError:
                return exc.code, {}
        except (OSError, ValueError):
            return None

    added = call(
        "POST",
        "/auth",
        Identity.load_or_create().token,
        {"name": "agentop CLI", "ttl_seconds": CLI_CLIENT_TTL_SECONDS},
    )
    if added is None or added[0] >= 400:
        return added
    # It answered once, so the request may have been acted on: never None, which a caller may retry without it.
    return call(method, path, added[1]["token"], body) or (503, {"detail": "The service stopped answering"})


_MANAGERS = {"systemd": "Run by its systemd unit.", "self": "Started with agentop serve."}
_NOT_ANSWERING = "Start it with agentop serve, or with the system service that runs it."


def _admin(config, method, path):
    """Ask the running service. Exits with an error if it doesn't answer or refuses."""
    return _answered(_service_api(config, method, path))


def _answered(answer):
    """The body of a `_service_api` answer. Exits with an error if there is none or it is a refusal."""
    if answer is None:
        print(f"Error: nothing is answering. {_NOT_ANSWERING}", file=sys.stderr)
        sys.exit(1)
    status, body = answer
    if status >= 400:
        print(f"Error: {body.get('detail', status)}", file=sys.stderr)
        sys.exit(1)
    return body


def cmd_service_status(args):
    from agentop.service.v3.common.instance import Config

    config = Config.load()
    answer = _service_api(config, "GET", "/conn/info")
    if answer is None:
        print(f"Nothing is answering on {config.host}:{config.port}. {_NOT_ANSWERING}")
        return
    status, info = answer
    if status >= 400:
        print(f"Something answered on {config.host}:{config.port}, but refused: {info.get('detail', status)}")
        return
    # The package version is stale in a checkout (an editable install keeps the one it was installed at).
    commit = info.get("commit")
    version = f"{info.get('ref') or info['version']} ({commit})" if commit else info["version"]
    print(f"{info['name']}: running on {config.host}:{config.port}, version {version}")
    print(_MANAGERS.get(info["manager"], "It can't stop, restart, or update itself."))


def cmd_service_diagnostics(args):
    from agentop.service.v3.common.instance import Config

    config = Config.load()
    answer = _service_api(config, "GET", "/conn/diagnostics")
    if answer is not None and answer[0] == 404:
        print("Error: the running service is older and doesn't report diagnostics. Update or restart it.", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(_answered(answer), indent=2))


HEALTHY, NOT_ANSWERING, NOT_HEALTHY = 0, 1, 2


def service_health(host, port, tls, timeout=2.0):
    """(exit code, message) for the service at host:port, asked on the health route of this same version."""
    import http.client
    import socket
    import ssl
    import urllib.error
    import urllib.request

    try:
        socket.create_connection((host, port), timeout=timeout).close()
    except OSError:
        return NOT_ANSWERING, f"Nothing is answering on {host}:{port}."
    scheme = "https" if tls else "http"
    url = f"{scheme}://{host}:{port}/api/v3/conn/health"
    # Its own certificate may be self-signed, and this is the service on this machine.
    context = ssl._create_unverified_context() if tls else None
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=context) as response:
            body = json.load(response)
    except urllib.error.HTTPError as exc:
        return NOT_HEALTHY, f"Something on {host}:{port} answered {url} with {exc.code}: not this version of agentop."
    except (http.client.HTTPException, OSError, ValueError) as exc:
        return NOT_HEALTHY, f"Something on {host}:{port} didn't answer {url} as agentop does: {exc}"
    if body.get("status") != "ok":
        return NOT_HEALTHY, f"The service on {host}:{port} says it isn't healthy: {body}"
    return HEALTHY, f"agentop is healthy on {scheme}://{host}:{port}"


def cmd_service_health(args):
    from agentop.service.v3.common.instance import Config

    config = Config.load()
    host = args.host or ("127.0.0.1" if config.host in ("0.0.0.0", "::") else config.host)
    port = args.port or config.port
    deadline = time.monotonic() + args.wait
    while True:
        code, message = service_health(host, port, config.tls)
        if code == HEALTHY or time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    print(message, file=sys.stdout if code == HEALTHY else sys.stderr)
    sys.exit(code)


def cmd_service_control(args):
    from agentop.service.v3.common.instance import Config

    # The service knows who runs it, systemd or agentop serve, and acts on itself.
    _admin(Config.load(), "POST", f"/ops/{args.service_command}")


def cmd_service_update(args):
    import time

    from agentop.service.v3 import self_update
    from agentop.service.v3.common.instance import Config

    # The service starts it, since only the service knows how to restart itself.
    previous = self_update.read_status()
    _admin(Config.load(), "POST", "/ops/update")

    shown = None
    while True:
        time.sleep(1)
        run = self_update.read_status()
        if not run or run == previous:
            continue
        if run["state"] == "running":
            if run["step"] != shown:
                print(f"{run['step']}...")
                shown = run["step"]
            continue
        if run["state"] == "done":
            print(run["message"] or f"Updated to {run['to_commit']}.")
            return
        print(f"Error: {run['message']}", file=sys.stderr)
        sys.exit(1)


def cmd_service_connect_info(args):
    from agentop.service.v3.common.instance import Config, Identity

    config = Config.load()
    scheme = "https" if config.tls else "http"
    address = args.url.rstrip("/") if args.url else f"{scheme}://{args.host or config.host}:{config.port}"
    # The token is in the fragment, which a browser never sends to a server.
    print(f"{address}#token={Identity.load_or_create().token}")


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def main():
    global_options = argparse.ArgumentParser(prog="agentop", add_help=False)
    global_options.add_argument(
        "--data-dir", type=Path, metavar="PATH", help="Agentop data folder (default: AGENTOP_HOME or ~/.agentop)"
    )

    # Stop at the command so its options can't influence plugin discovery.
    bootstrap = argparse.ArgumentParser(prog="agentop", parents=[global_options], add_help=False)
    bootstrap.add_argument("command_args", nargs=argparse.REMAINDER)
    early, _ = bootstrap.parse_known_args()

    from agentop.paths import HOME_ENV

    if data_dir := early.data_dir or os.environ.get(HOME_ENV):
        try:
            os.environ[HOME_ENV] = str(Path(data_dir).expanduser().resolve())
        except (OSError, RuntimeError, ValueError) as exc:
            bootstrap.error(f"invalid Agentop data directory: {exc}")

    from agentop import harnesses

    parser = argparse.ArgumentParser(
        prog="agentop",
        parents=[global_options],
        description="Manage AI agent sessions (Claude, Codex, Antigravity) in tmux.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run 'agentop <command> --help' for a command's options. Exits 1 on an error.",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # list
    p_list = sub.add_parser(
        "list",
        help="Show all running agent sessions",
        description=(
            "List all running agent sessions detected on this machine.\n"
            "Scans live processes and enriches with token usage and git info.\n"
            "Use --json for full machine-readable output."
        ),
    )
    p_list.add_argument("--json", action="store_true", help="Output as JSON array")

    # start
    def _session_name_type(val):
        if not _ops().is_valid_short_name(val):
            raise argparse.ArgumentTypeError(
                "session name must be 1-32 letters, digits, '-' or '_', starting with a letter or digit"
            )
        return val

    p_start = sub.add_parser(
        "start",
        help="Launch a new agent session in tmux",
        description=(
            "Start a new agent session in a managed tmux session.\n"
            "The tmux session is named {session_name}-{pid} automatically.\n"
            "After starting, attach with:  tmux attach-session -t <session>"
        ),
    )
    p_start.add_argument("session_name", type=_session_name_type, help="Session name (max 31 chars)")
    p_start.add_argument("--tool", required=True, choices=harnesses.names())
    p_start.add_argument("--cwd", help="Working directory (default: the project's folder)")
    p_start.add_argument("--project", help="The project to start it in (default: this session's, else default)")
    p_start.add_argument("--model", help='Its model by name or ID (default: the tool\'s own), such as "Opus 5.5" or "GPT-6.2-Sol"')
    p_start.add_argument("--prompt", help="Its first prompt, typed in once it is up, after a line about its project; '-' reads it from stdin")
    p_start.add_argument(
        "--no-remote-control",
        action="store_true",
        help="Do not expose a Claude session through claude.ai remote control",
    )
    p_start.add_argument("--json", action="store_true", help="Print the started session's info as JSON")

    # past-session
    p_past = sub.add_parser("past-session", help="A project's ended sessions: list, show, conversation, resume, delete")
    past_sub = p_past.add_subparsers(dest="past_command", metavar="<subcommand>")
    p_past_list = past_sub.add_parser("list", help="The project's ended sessions agentop started, newest first")
    p_past_list.add_argument("--limit", type=int, default=50, help="Maximum number of results (default: 50)")
    past_target = "Its name in this project, <project>/<name>, or its id"
    p_past_show = past_sub.add_parser("show", help="An ended session's info, and what its transcript holds")
    p_past_conversation = past_sub.add_parser("conversation", help="An ended session's main conversation")
    p_past_conversation.add_argument("--last", type=int, default=50, help="How many of its last messages (default: 50)")
    p_past_resume = past_sub.add_parser(
        "resume", help="Start a session holding an ended one's conversation, in its project and folder"
    )
    p_past_resume.add_argument("--name", type=_session_name_type, help="Its name (default: the old one, or a free variant)")
    p_past_delete = past_sub.add_parser("delete", help="Delete an ended session's conversation from its tool, for good")
    for p_sub in (p_past_show, p_past_conversation, p_past_resume, p_past_delete):
        p_sub.add_argument("session", help=past_target)
    for p_sub in (p_past_list, p_past_show, p_past_conversation, p_past_resume, p_past_delete):
        p_sub.add_argument("--project", help="The project (default: this session's, else default)")
        p_sub.add_argument("--json", action="store_true")

    # rename
    p_rename = sub.add_parser(
        "rename", help="Give a running session another name in its project; its id and tmux session stay"
    )
    p_rename.add_argument("session", help="Session name in this project, <project>/<name>, or its id")
    p_rename.add_argument("new_name", type=_session_name_type)
    p_rename.add_argument("--project", help="The project to look the name up in (default: this session's, else default)")
    p_rename.add_argument("--json", action="store_true")

    # show, state
    p_show = sub.add_parser("show", help="A running session's info: its project, tool, model, folder, process")
    p_show.add_argument("session", help="Session name in this project, <project>/<name>, or its id")
    p_show.add_argument("--project", help="The project to look the name up in (default: this session's, else default)")
    p_show.add_argument("--json", action="store_true")
    p_state = sub.add_parser(
        "state", help="Whether a running session is IDLE or NON_IDLE, and since when",
        description="IDLE: ready for a prompt. NON_IDLE: starting, working, or waiting on a question or permission.\n"
        "Status comes from the service's monitor: without the service running, it is NON_IDLE (unknown).",
    )
    p_state.add_argument("session", help="Session name in this project, <project>/<name>, or its id")
    p_state.add_argument("--project", help="The project to look the name up in (default: this session's, else default)")
    p_state.add_argument("--json", action="store_true")

    # stop
    p_stop = sub.add_parser(
        "stop",
        help="Gracefully stop a managed session",
        description=(
            "Send /exit to the agent, wait 3 s, then kill the tmux session.\n"
            "Only sessions started with 'agentop start' can be stopped."
        ),
    )
    p_stop.add_argument("name", help="Session name in this project, <project>/<name>, or its id")
    p_stop.add_argument("--project", help="The project to look the name up in (default: this session's, else default)")
    p_stop.add_argument("--json", action="store_true")

    # clear
    p_clear = sub.add_parser(
        "clear",
        help="Start a fresh conversation in a managed session",
        description=(
            "Type the tool's own clear command into an idle managed session. The agent and its tmux\n"
            "session keep running, and the earlier conversation stays saved. Refused while a turn runs,\n"
            "or when unsent text or a dialog is on screen.\n"
            "With --after-turn it returns at once, and the session is cleared when its turn ends: the way\n"
            "for an agent to clear itself."
        ),
    )
    p_clear.add_argument("name", nargs="?", help="Session name in this project, <project>/<name>, or its id (default: this session)")
    p_clear.add_argument("--after-turn", action="store_true", help="Clear it when its running turn ends, within 60 s")
    p_clear.add_argument("--then", metavar="PROMPT", help="With --after-turn: the prompt to send after the clear (- reads stdin)")
    p_clear.add_argument("--project", help="The project to look the name up in (default: this session's, else default)")
    p_clear.add_argument("--json", action="store_true")

    # send
    p_send = sub.add_parser(
        "send",
        help="Type a prompt into another session and submit it",
        description=(
            "Type a prompt into a live managed session, as if the user typed it, and submit it.\n"
            "The target is a session's name in the sender's project, ignoring case, or <project>/<name>\n"
            "for another project's. Nothing comes back: switch to that session to follow it.\n"
            "Run from inside tmux, the prompt starts with a line naming the sending session."
        ),
    )
    p_send.add_argument("target", help="Session name in this project, e.g. dev, or <project>/<name> for another")
    p_send.add_argument("--project", help="The project to look the name up in (default: this session's, else default)")
    p_send.add_argument("prompt", nargs="?", help="The prompt; '-' or none reads it from stdin")
    p_send.add_argument("--no-header", action="store_true", help="Don't add the [agentop send from …] line")
    p_send.add_argument("--json", action="store_true")

    # project
    p_project = sub.add_parser("project", help="Projects: list, show, sessions, create, close")
    project_sub = p_project.add_subparsers(dest="project_command", metavar="<subcommand>")
    p_plist = project_sub.add_parser("list", help="Every open project, with its owner and folder")
    p_plist.add_argument("--json", action="store_true")
    p_pshow = project_sub.add_parser("show", help="A project's info (default: this session's)")
    p_pshow.add_argument("name", nargs="?")
    p_pshow.add_argument("--project", help=argparse.SUPPRESS)
    p_pshow.add_argument("--json", action="store_true")
    p_psessions = project_sub.add_parser("sessions", help="A project's running sessions (default: this session's)")
    p_psessions.add_argument("name", nargs="?")
    p_psessions.add_argument("--project", help=argparse.SUPPRESS)
    p_psessions.add_argument("--json", action="store_true")
    p_pcreate = project_sub.add_parser(
        "create", help="Make a project: its folder and record. A closed project's kept folder is taken as it is"
    )
    p_pcreate.add_argument("name")
    p_pcreate.add_argument("--json", action="store_true")
    p_pclose = project_sub.add_parser(
        "close", help="Stop a project's sessions and drop its record; its folder is kept. A plugin's project is closed by its plugin"
    )
    p_pclose.add_argument("name")
    p_pclose.add_argument("--json", action="store_true")

    # harness-catalogue
    p_harness_catalogue = sub.add_parser("harness-catalogue", help="The harness catalogue: the agent tools on this host and the models each lists")
    harness_catalogue_sub = p_harness_catalogue.add_subparsers(dest="harness_catalogue_command", metavar="<subcommand>")
    p_h_refresh = harness_catalogue_sub.add_parser("refresh", help="Find the agent tools and ask each for its models now, and save them")
    p_h_refresh.add_argument("--timeout", type=float, default=25.0, help="Seconds to wait for each tool (default: 25)")
    p_h_refresh.add_argument("--json", action="store_true")
    p_h_list = harness_catalogue_sub.add_parser("list", help="Show the saved catalogue, without asking the tools")
    p_h_list.add_argument("--json", action="store_true")

    # serve
    p_serve = sub.add_parser("serve", help="Run the service in the foreground")
    p_serve.add_argument("--host", help="Address to listen on (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, help="Port to listen on (default: 9775)")
    p_serve.add_argument("--name", help="Name shown to clients (default: hostname)")
    p_serve.add_argument("--tls-cert", help="TLS certificate file")
    p_serve.add_argument("--tls-key", help="TLS private key file")
    p_serve.add_argument(
        "--update-from",
        choices=["main", "release"],
        help="What Update follows: the main branch (default), or the newest vX.Y.Z release tag",
    )

    # open
    sub.add_parser("open", help="Open the web app in a browser, signed in")

    # service
    p_service = sub.add_parser("service", help="Control the service, and get its access details")
    service_sub = p_service.add_subparsers(dest="service_command", metavar="<subcommand>")
    service_sub.add_parser("status", help="Show whether the service is running")
    p_health = service_sub.add_parser(
        "health", help="Check that the service answers as this version does. Exit 0 healthy, 1 nothing answering, 2 something else"
    )
    p_health.add_argument("--host", help="Where to ask (default: the configured host, 127.0.0.1 for 0.0.0.0)")
    p_health.add_argument("--port", type=int, help="Port to ask (default: the configured port)")
    p_health.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="Keep asking until healthy, for up to this long")
    service_sub.add_parser(
        "diagnostics", help="Print what the running service measured of itself since it started, as JSON: latency, memory, terminals, slow operations"
    )
    service_sub.add_parser("stop", help="Stop the service. Sessions keep running")
    service_sub.add_parser("restart", help="Restart the service. Sessions keep running")
    service_sub.add_parser("update", help="Update from git, and go back if the new version fails")
    p_token = service_sub.add_parser("token", help="Print the service token, which signs a client in")
    p_token.add_argument("--rotate", action="store_true", help="Replace it. Clients already signed in stay signed in")
    p_token.add_argument("--revoke-clients", action="store_true", help="With --rotate: also sign out every client")
    p_clients = service_sub.add_parser("clients", help="List the clients signed in, or sign one out")
    p_clients.add_argument("--revoke", metavar="ID", help="Sign out this client")
    p_clients.add_argument("--revoke-all", action="store_true", help="Sign out every client")
    p_connect = service_sub.add_parser("connect-info", help="Print a string to paste into Add Service in the app")
    p_connect.add_argument("--host", help="Address other machines use to reach this service")
    p_connect.add_argument("--url", help="Full address when behind a proxy, e.g. http://203.0.113.9:7700/agentop")

    # Reserve the core names before importing plugin commands.
    from agentop import plugin

    plugin_commands = plugin.add_commands(sub, reserved=set(sub.choices))

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(0)

    if args.command in plugin_commands:
        plugin_commands[args.command](args)
        return

    if args.command == "project":
        if not args.project_command:
            p_project.print_help()
            sys.exit(0)
        {
            "list": cmd_project_list,
            "show": cmd_project_show,
            "sessions": cmd_project_sessions,
            "create": cmd_project_create,
            "close": cmd_project_close,
        }[args.project_command](args)
        return

    if args.command == "past-session":
        if not args.past_command:
            p_past.print_help()
            sys.exit(0)
        {
            "list": cmd_past_list,
            "show": cmd_past_show,
            "conversation": cmd_past_conversation,
            "resume": cmd_past_resume,
            "delete": cmd_past_delete,
        }[args.past_command](args)
        return

    if args.command == "service":
        if not args.service_command:
            p_service.print_help()
            sys.exit(0)
        {
            "status": cmd_service_status,
            "health": cmd_service_health,
            "diagnostics": cmd_service_diagnostics,
            "stop": cmd_service_control,
            "restart": cmd_service_control,
            "update": cmd_service_update,
            "token": cmd_service_token,
            "clients": cmd_service_clients,
            "connect-info": cmd_service_connect_info,
        }[args.service_command](args)
        return

    if args.command == "harness-catalogue":
        if not args.harness_catalogue_command:
            p_harness_catalogue.print_help()
            sys.exit(0)
        cmd_harness_catalogue(args)
        return

    {
        "list": cmd_list,
        "rename": cmd_rename,
        "start": cmd_start,
        "show": cmd_show,
        "state": cmd_state,
        "stop": cmd_stop,
        "clear": cmd_clear,
        "send": cmd_send,
        "serve": cmd_serve,
        "open": cmd_open,
    }[
        args.command
    ](args)


if __name__ == "__main__":
    main()
