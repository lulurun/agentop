"""What a failed start's kept pane lines hide, and what stays readable."""

import pytest

from agentop.core.launch import redact

HIDDEN = [
    ("OPENAI_API_KEY=abc123shortsecret", "abc123shortsecret"),
    ("export MY_SERVICE_TOKEN=hunter2value", "hunter2value"),
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPx", "wJalrXUtnFEMI"),
    ("Authorization: Bearer shortbearer123", "shortbearer123"),
    ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("curl -H 'Authorization: Token abc123short'", "abc123short"),
    ('{"token": "abc123short"}', "abc123short"),
    ('{"api_key":"k-12"}', "k-12"),
    ("--token abc123short", "abc123short"),
    ("--api-key=abc123short", "abc123short"),
    ("mytool --password hunter2 --verbose", "hunter2"),
    ("https://user:hunter2@host/", "hunter2"),
    ("git clone https://x-access-token:ghs_abc@github.com/o/r", "ghs_abc"),
    ("eyJhbGciOi.eyJzdWIi.c2ln", "eyJzdWIi"),
    ('PASSWORD="my secret value"', "my secret value"),
    ("db_pass: 'a b c'", "a b c"),
    ("apiKey: abc123", "abc123"),
    ("Cookie: sid=abc123; theme=dark", "abc123"),
    ("using bearer abcdefgh", "abcdefgh"),
    ("GITHUB_PAT=abc", "=abc"),
    ("ghp_" + "a" * 36, "a" * 36),
    ("sk-proj-abcdefgh1234", "abcdefgh1234"),
    ("AKIAABCDEFGHIJKL", "ABCDEFGHIJKL"),
    ("x" * 48, "x" * 48),
]

READABLE = [
    "zsh: command not found: claude",
    "bash: claude: command not found",
    "fish: Unknown command: claude",
    "pyenv: cannot rehash: /home/me/.pyenv/shims/.pyenv-shim exists",
    "export PATH=/home/me/.local/bin:/usr/bin",
    "nvm: N/A: version \"v99\" is not yet installed",
    "/home/me/.zshrc:12: no such file or directory: /opt/missing.sh",
    "Permission denied (publickey).",
    "error: the token expired, sign in again",
    "me@host ~/project %",
    "Last login: Fri Dec 25 10:00:00 on ttys001",
    "Error: unknown option '--fast'",
]


@pytest.mark.parametrize(("line", "secret"), HIDDEN)
def test_secret_values_are_hidden(line, secret):
    shown = redact(line)
    assert secret not in shown and "[redacted]" in shown


@pytest.mark.parametrize("line", READABLE)
def test_ordinary_startup_lines_stay_readable(line):
    assert redact(line) == line


def test_the_name_stays_so_the_line_still_says_what_was_set():
    assert redact("export MY_SERVICE_TOKEN=hunter2value") == "export MY_SERVICE_TOKEN=[redacted]"
    assert redact('{"token": "abc 123"}') == '{"token": [redacted]}'
