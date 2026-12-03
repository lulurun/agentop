"""Send one bounded method envelope through the source service to its attached client."""
from __future__ import annotations

import argparse
import ipaddress
import json
import secrets
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from agentop import ops
from agentop.service import config, identity

MAX_FRAME = 512 * 1024


class CallError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def call(method: str, arguments: list, service: str | None = None) -> dict:
    source = ops.current_session()
    if source is None:
        raise CallError("Run from a managed source session attached to this client")
    settings = config.load()
    service = service or f"{'https' if settings.tls else 'http'}://localhost:{settings.port}"
    parsed = urlsplit(service)
    try:
        loopback = parsed.hostname == "localhost" or ipaddress.ip_address(parsed.hostname or "").is_loopback
    except ValueError:
        loopback = False
    if not loopback or parsed.scheme not in ("http", "https") or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise CallError("Source service must be an explicit loopback HTTP(S) address")
    try:
        token = json.loads(identity.identity_path().read_text())["token"]
    except (OSError, ValueError, KeyError):
        raise CallError("Cannot read this source service's existing access token") from None
    request_id = f"{int(time.time() * 1000)}-{secrets.token_urlsafe(16)}"
    payload = {"version": 1, "id": request_id, "source": source[0], "method": method, "arguments": arguments}
    raw = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode()
    if len(raw) > MAX_FRAME:
        raise CallError("Serialized client call is too large")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    login = Request(service.rstrip("/") + "/api/v2/auth/clients",
                    data=json.dumps({"name": "CLI client-call", "ttl_seconds": 60}).encode(),
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(login, timeout=10) as response:
            client_token = json.loads(response.read(MAX_FRAME))["token"]
        if not isinstance(client_token, str) or not client_token:
            raise ValueError
    except (OSError, ValueError, KeyError):
        raise CallError("Cannot sign this command in to the source service") from None
    request = Request(service.rstrip("/") + "/api/v2/client-calls", data=raw,
                      headers={"Authorization": f"Bearer {client_token}", "Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(request, timeout=50) as response:
            result = response.read(MAX_FRAME + 1)
        if len(result) > MAX_FRAME:
            return {"status": "unknown", "reason": "client_result_too_large", "id": request_id}
        value = json.loads(result)
        if not isinstance(value, dict) or value.get("status") not in ("ok", "failed", "unknown"):
            raise ValueError
        return {**value, "id": request_id}
    except HTTPError as error:
        try:
            reason = json.loads(error.read(MAX_FRAME)).get("detail", "Client call rejected")
        except (ValueError, AttributeError):
            reason = "Client call rejected"
        return {"status": "unknown" if "already reserved" in str(reason) else "failed", "reason": reason, "id": request_id}
    except (OSError, URLError, ValueError):
        return {"status": "unknown", "reason": "source_transport_lost; inspect before retrying", "id": request_id}


def emit(result: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    elif result["status"] == "ok":
        print(json.dumps(result.get("value"), ensure_ascii=False, indent=2))
    else:
        print(f"{result['status']}: {result.get('reason', 'Client call failed')}")
    raise SystemExit(0 if result["status"] == "ok" else 2 if result["status"] == "unknown" else 1)


def command(args: argparse.Namespace) -> None:
    try:
        arguments = json.loads(args.arguments)
        if not isinstance(arguments, list):
            raise ValueError
        result = call(args.method, arguments, args.service)
    except (CallError, ValueError) as error:
        result = {"status": "failed", "reason": str(error)}
    emit(result, args.json)
