"""Trusted side of the sandbox: provider transport with the owner's credentials, and one attempt's Relay requests."""

import http.client
import http.server
import json
import logging
import os
import re
import socketserver
import stat
import threading
from pathlib import Path
from urllib.parse import urlsplit

LOG = logging.getLogger(__name__)
UPSTREAM_ENV = 'AGENTOP_RELAY_PROVIDER_UPSTREAM'
PLACEHOLDER = 'relay-broker-placeholder'
ROUTES = {
    'codex': (('POST', '/v1/responses'), ('POST', '/v1/responses/compact'), ('GET', '/v1/models')),
    'claude': (('POST', '/v1/messages'), ('POST', '/v1/messages/count_tokens')),
}
DROPPED = ('authorization', 'x-api-key', 'cookie', 'host', 'content-length', 'connection', 'chatgpt-account-id',
           'proxy-authorization', 'accept-encoding', 'transfer-encoding', 'upgrade', 'expect')
# Provider tools which start another agent, as each CLI names them in a request.
SPAWN_TOOLS = {'codex': {'spawn_agent', 'spawn_agents_on_csv', 'followup_task', 'resume_agent', 'send_input'},
               'claude': {'Agent', 'Task', 'Workflow'}}
CONVERSATION_HEADERS = {'codex': ('thread-id', 'session-id', 'session_id'), 'claude': ('x-claude-code-session-id',)}
MAX_BODY = 32 * 1024 * 1024
MAX_REQUEST = 256 * 1024
REQUEST_NAME = re.compile(r'[0-9a-f]{32}\.json')


class NoCredential(ValueError):
    pass


def home(variable, name):
    moved = os.environ.get(variable)
    return Path(moved).expanduser() if moved else Path.home() / name


def credential(tool):
    """(kind, upstream origin, path prefix, headers), read fresh so the owner's sign-in stays current."""
    try:
        if tool == 'codex':
            auth = json.loads((home('CODEX_HOME', '.codex') / 'auth.json').read_text())
            tokens = auth.get('tokens') or {}
            if tokens.get('access_token') and auth.get('auth_mode') != 'apikey':
                headers = {'Authorization': f'Bearer {tokens["access_token"]}'}
                if tokens.get('account_id'):
                    headers['chatgpt-account-id'] = tokens['account_id']
                return 'oauth', 'https://chatgpt.com', '/backend-api/codex', headers
            if key := auth.get('OPENAI_API_KEY') or os.environ.get('OPENAI_API_KEY'):
                return 'key', 'https://api.openai.com', '/v1', {'Authorization': f'Bearer {key}'}
        else:
            if key := os.environ.get('ANTHROPIC_API_KEY'):
                return 'key', 'https://api.anthropic.com', '/v1', {'x-api-key': key}
            auth = json.loads((home('CLAUDE_CONFIG_DIR', '.claude') / '.credentials.json').read_text())
            if token := auth.get('claudeAiOauth', {}).get('accessToken'):
                return 'oauth', 'https://api.anthropic.com', '/v1', {'Authorization': f'Bearer {token}'}
    except (OSError, ValueError, AttributeError):
        pass
    raise NoCredential(f'No usable {tool} sign-in for the broker. Sign in to {tool} on the host.')


def upstream(tool):
    kind, origin, prefix, headers = credential(tool)
    # Only a loopback override, so this cannot send a credential off the host.
    if override := os.environ.get(UPSTREAM_ENV):
        if urlsplit(override).hostname != '127.0.0.1':
            raise NoCredential(f'{UPSTREAM_ENV} may only name 127.0.0.1')
        origin = override
    return kind, origin, prefix, headers


def offered_tools(value):
    """The tool names a request offers the model, at the top level or inside input items."""
    names = set()
    stack = list(value.get('tools') or [])
    for item in value.get('input') or []:
        if isinstance(item, dict):
            stack.extend(item.get('tools') or [])
    while stack:
        tool = stack.pop()
        if isinstance(tool, dict):
            names.add(tool.get('name'))
            stack.extend(tool.get('tools') or [])
    return names


class OneAgent:
    """A no-subagents turn: one conversation, offered no tool which starts another agent."""

    def __init__(self, tool, conversation=None):
        self.tool, self.conversation = tool, conversation
        self.lock = threading.Lock()

    def violation(self, headers, body):
        if headers.get('Content-Encoding'):
            return 'a compressed request cannot be checked'
        try:
            value = json.loads(body)
            spawning = offered_tools(value) & SPAWN_TOOLS[self.tool]
        except (ValueError, TypeError, AttributeError):
            return 'the request cannot be checked'
        if spawning:
            return f'the request offers {", ".join(sorted(spawning))}'
        found = next((headers[name] for name in CONVERSATION_HEADERS[self.tool] if headers.get(name)), None)
        with self.lock:
            self.conversation = self.conversation or found
            if not found or found != self.conversation:
                return 'the request belongs to another agent conversation'
        return None


class ProviderHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def address_string(self):
        return 'worker'

    def refuse(self, code, reason):
        body = json.dumps({'error': {'type': 'relay_broker', 'message': reason}}).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def forward(self):
        tool, denied = self.server.tool, self.server.denied
        route = urlsplit(self.path)
        length = self.headers.get('Content-Length', '0')
        if ((self.command, route.path) not in ROUTES[tool] or route.scheme or route.netloc
                or self.headers.get('Upgrade') or self.headers.get('Transfer-Encoding')
                or not length.isdigit() or int(length) > MAX_BODY):
            denied('provider-route', f'{self.command} {route.path[:120]}')
            return self.refuse(404, 'The broker does not forward this request')
        body = self.rfile.read(int(length))
        if self.server.guard and self.command == 'POST' and (reason := self.server.guard.violation(self.headers, body)):
            denied('subagent', reason)
            return self.refuse(403, f'Subagents are disabled for this Worker: {reason}')
        try:
            _, origin, prefix, auth = upstream(tool)
        except NoCredential as exc:
            return self.refuse(401, str(exc))
        headers = {k: v for k, v in self.headers.items() if k.lower() not in DROPPED}
        headers.update(auth)
        if tool == 'claude' and 'Authorization' in auth:
            beta = headers.pop('anthropic-beta', '')
            headers['anthropic-beta'] = ','.join(dict.fromkeys([*filter(None, beta.split(',')), 'oauth-2025-04-20']))
        target = urlsplit(origin)
        kind = http.client.HTTPSConnection if target.scheme == 'https' else http.client.HTTPConnection
        connection = kind(target.netloc, timeout=600)
        try:
            path = prefix + route.path.removeprefix('/v1') + (f'?{route.query}' if route.query else '')
            connection.request(self.command, path, body=body, headers=headers)
            response = connection.getresponse()
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in ('connection', 'transfer-encoding', 'content-length', 'set-cookie'):
                    self.send_header(key, value)
            self.send_header('Connection', 'close')
            self.end_headers()
            while chunk := response.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            if not self.wfile.closed:
                try:
                    self.refuse(502, 'The provider could not be reached')
                except OSError:
                    pass
        finally:
            connection.close()
            self.close_connection = True

    do_GET = do_POST = forward


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class Broker:
    """Serves one attempt from `folder`: its `requests` are Worker-written, its `replies` only Relay writes."""

    def __init__(self, folder, tool, answer, denied, guard=None):
        self.requests, self.replies = folder / 'requests', folder / 'replies'
        self.answer, self.denied = answer, denied
        self.seen = set()
        for name in (self.requests, self.replies, folder / 'sock'):
            name.mkdir(mode=0o700, exist_ok=True)
        self.stopping = threading.Event()
        self.mail = threading.Thread(target=self.serve_requests, daemon=True)
        self.mail.start()
        self.provider = None
        if tool:
            self.provider = Server(str(folder / 'sock' / 'provider.sock'), ProviderHandler)
            self.provider.tool, self.provider.denied, self.provider.guard = tool, denied, guard
            threading.Thread(target=self.provider.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()

    def serve_requests(self):
        while not self.stopping.wait(0.05):
            self.collect()
        self.collect()

    def collect(self):
        for path in sorted(self.requests.glob('*.json')):
            if not REQUEST_NAME.fullmatch(path.name) or path.name in self.seen:
                continue
            try:
                value = read_request(path)
                reply = {'ok': self.answer(value)}
            except (ValueError, TypeError) as exc:
                reply = {'error': str(exc)}
            except Exception as exc:
                # The mailbox must outlive one bad request.
                LOG.exception('Worker request failed')
                reply = {'error': f'Relay could not complete the request: {exc}'}
            # Remembered in case it cannot be removed, such as a folder of that name.
            self.seen.add(path.name)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            temporary = self.replies / f'{path.name}.tmp'
            temporary.write_text(json.dumps(reply))
            os.replace(temporary, self.replies / path.name)

    def close(self):
        # Answer what the Worker sent before it exited.
        self.stopping.set()
        self.mail.join(timeout=30)
        if self.provider:
            self.provider.shutdown()
            self.provider.server_close()


def read_request(path):
    """Read a Worker-written file without following a link or blocking on a pipe."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('A request must be a regular file')
        content = stream.read(MAX_REQUEST + 1)
    if len(content) > MAX_REQUEST:
        raise ValueError('The request is too large')
    value = json.loads(content)
    if not isinstance(value, dict):
        raise TypeError('Expected one request object')
    return value
