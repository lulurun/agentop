"""Synthetic screens which show a made-up secret, laid out as each tool draws its own, at any width."""

import base64
import hashlib
import json
import re
import textwrap

TOOLS = ("claude", "codex", "antigravity")
WIDTHS = (44, 80, 200)
WINDOW = 8


def made_up(size, seed="agentop"):
    """Letters and digits no scanner takes for a real key, the same each time."""
    found = "".join(re.sub(r"\W", "", base64.b64encode(hashlib.sha256(f"{seed}{n}".encode()).digest()).decode()) for n in range(size // 30 + 1))
    return found[:size]


def _password(size):
    # No name, no known form, and no run of 40 token characters.
    return ".".join(textwrap.wrap(made_up(size, "password"), 17))


def _pem(size):
    kind = "PRIVATE KEY"
    return "\n".join([f"-----BEGIN {kind}-----", *textwrap.wrap(made_up(max(size, 160), "pem"), 64), f"-----END {kind}-----"])


# Each form: the secret of a given size, and the command which holds it.
FORMS = {
    "prefix": (lambda n: "sk-" + made_up(n, "prefix"), "tool login {}"),
    "bearer": (lambda n: made_up(n, "bearer"), "curl https://example.invalid/v1 -H 'Authorization: Bearer {}'"),
    "assignment": (lambda n: made_up(n, "assignment"), "SERVICE_TOKEN={} ./deploy --all"),
    "password": (_password, "echo {} | login ann"),
    "private_key": (_pem, "printf '{}' | ssh-add -"),
    "url": (lambda n: made_up(n, "url"), "git clone https://ann:{}@example.invalid/repo.git"),
}
CUTS = ("wrapped", "ellipsis", "edge")


def secret(form, size):
    return FORMS[form][0](size)


def leaked(value, text):
    """The pieces of the secret in `text`, also where a line break or its JSON or SQL form stands inside one."""
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    joined = re.sub(r"(?:\s|\\n|[│┃|])+", "", text)
    lines = [line for line in value.splitlines() if "PRIVATE KEY" not in line]
    pieces = {line[at:at + WINDOW] for line in lines for at in range(max(1, len(line) - WINDOW + 1))}
    return sorted(p for p in pieces if p in text or p in joined)


def command(form, size):
    return FORMS[form][1].format(secret(form, size))


def drawn(text, width, indent=" "):
    """`text` with the tool's own line breaks, wherever the pane ends."""
    room = width - 2 * len(indent)
    return [indent + line[at:at + room] for line in text.splitlines() for at in range(0, len(line) or 1, room)]


def _dialog(tool, body, width):
    if tool == "claude":
        return ["─" * width, " Bash command", "", *body, "", " Do you want to proceed?", " ❯ 1. Yes", "   2. No", "",
                " Esc to cancel · Tab to amend"], 3
    if tool == "codex":
        return ["  Would you like to run the following command?", "", *body, "",
                "› 1. Yes, proceed (y)", "  2. No, and tell Codex what to do differently (esc)", "",
                "  Press enter to confirm or esc to cancel"], 2
    return ["Requesting permission for:", *body, "", "Do you want to proceed?", "> 1. Yes", "  2. No", "",
            "↑/↓ Navigate · enter Select"], 1


def approval(tool, form, width, cut="wrapped", size=100):
    """A dialog asking to run a command with the secret in it."""
    body = drawn(command(form, size), width)
    if cut == "ellipsis":
        # Of a key over several lines, two of its own.
        body = body[:3 if form == "private_key" else 2]
        body[-1] = body[-1][:width - 3] + "…"
    lines, at = _dialog(tool, body, width)
    if cut == "edge":
        # The pane is too low for the command: its first lines, and what stood above them, are gone.
        lines = lines[at + max(0, len(body) - 3):]
    return "\n".join(lines) + "\n"


def question_with(tool, value, width):
    """A dialog whose question itself names the secret, as a file name, a server or a tool can."""
    ask = {"claude": f"Do you want to create {value}?", "codex": f"Allow the example server to run tool {value}?",
           "antigravity": f"Allow calling this tool {value}?"}[tool]
    lines, at = _dialog(tool, [], width)
    keep = {"claude": lines[:2] + drawn(ask, width) + lines[5:], "codex": drawn(ask, width) + lines[2:],
            "antigravity": drawn(ask, width) + lines[3:]}[tool]
    return "\n".join(keep) + "\n"


def boxed(tool, above, width, foot=None):
    """The conversation's last lines above an idle input line."""
    rule = "─" * width
    mark = {"claude": "❯ ", "codex": "› Ask Codex to do anything", "antigravity": ">"}[tool]
    foot = foot or {"claude": "  ⏵⏵ bypass permissions on (shift+tab to cycle)", "codex": "  gpt-6-codex default · /work/proj · X",
                    "antigravity": "? for shortcuts"}[tool]
    return "\n".join([*above, "", rule, mark, rule, foot]) + "\n"


def other_screens(value, width):
    """{name: (tool, screen)}: places outside a dialog where a command's or an agent's words can stand."""
    return {
        "claude spinner": ("claude", boxed("claude", [f"✶ Deploying with {value}… (17s · ↓ 9 tokens)"], width)),
        "claude spinner without a clock": ("claude", boxed("claude", [f"✶ Deploying with {value}…"], width,
                                                              "  ⏵⏵ bypass permissions on · esc to interrupt")),
        "claude subagent": ("claude", boxed("claude", ["● Started"], width, f"  ◯ general-purpose {value} 5s")),
        "claude footer": ("claude", boxed("claude", ["● Done"], width, f"  {value}")),
        "claude limit name": ("claude", boxed("claude", drawn(f"  ⎿  You've hit your {value} limit · resets 7pm (UTC)", width, ""), width)),
        "claude reset time": ("claude", boxed("claude", drawn(f"  ⎿  You've hit your weekly limit · resets {value} 7pm (UTC)", width, ""), width)),
        "claude sign-in": ("claude", boxed("claude", drawn(f"  ⎿  Invalid API key {value} · Please run /login", width, ""), width)),
        "codex activity": ("codex", boxed("codex", [f"• Running {value} (5s • esc to interrupt)"], width)),
        "codex background": ("codex", boxed("codex", [f"• Done {value}", "  1 background terminal running " + value], width)),
        "codex limit": ("codex", boxed("codex", drawn(f"■ You've hit your usage limit. {value} try again at 7:05 PM.", width, ""), width)),
        "codex sign-in": ("codex", boxed("codex", drawn(f"■ {value} was refused. Please sign in again.", width, ""), width)),
        "antigravity limit": ("antigravity", boxed("antigravity", drawn(f"⚠ You've reached your {value} limit. Resets Dec 31 at 8:21 AM.",
                                                                        width, ""), width)),
        "antigravity footer": ("antigravity", boxed("antigravity", ["● Done"], width, value)),
    }
