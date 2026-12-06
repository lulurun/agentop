"""Isolation, observation and cleanup for the lifecycle spec. Observers read; Agentop actions go through the CLI."""

import json
import os
import re
import shutil
import signal
import socket
import time
from pathlib import Path

import psutil

from agentop.core.conversation import lines, records

OUTER_ENV = "AGENTOP_SPEC_OUTER"
CASE_ENV = "AGENTOP_SPEC_CASE"
TIMEOUTS = {"startup": 60.0, "response": 120.0, "control": 30.0}
BANNERS = {"claude": "Claude Code v", "codex": ">_ OpenAI Codex", "antigravity": "Antigravity CLI"}
_SECRET = re.compile(
    r"https://claude\.ai/code/\S+|eyJ[\w-]+(?:\.[\w-]+)*|sk-[\w-]{8,}|ya29\.[\w.-]+|1//[\w-]+|(?i:bearer)\s+\S+"
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+|(?<![\w/-])[A-Za-z0-9_]{40,}"
)


class CatalogueError(Exception):
    pass


def installed_tools(path: Path) -> dict[str, dict]:
    """The catalogue's entries marked installed. Raises CatalogueError when there are none to run."""
    try:
        tools = json.loads(path.read_text())["tools"]
        if not isinstance(tools, dict) or not all(isinstance(v, dict) for v in tools.values()):
            raise TypeError("tools must map names to entries")
    except OSError as exc:
        raise CatalogueError(f"Can't read {path}: {exc}. Run agentop harness-catalogue refresh yourself first.") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise CatalogueError(f"Invalid CLI catalogue {path}: {type(exc).__name__}: {exc}") from exc
    found = {name: entry for name, entry in tools.items() if entry.get("installed") is True}
    if not found:
        raise CatalogueError(f"No CLI is marked installed in {path}: nothing was run.")
    return found


def timeout(name: str) -> float:
    key = f"AGENTOP_SPEC_{name.upper()}_TIMEOUT"
    value = float(os.environ.get(key, TIMEOUTS[name]))
    if not 0 < value <= 900:
        raise ValueError(f"{key} must be over 0 and at most 900 seconds")
    return value


def model_for(tool: str, entry: dict) -> str | None:
    """AGENTOP_SPEC_MODEL_<TOOL>, else the catalogue's first light model."""
    chosen = os.environ.get(f"AGENTOP_SPEC_MODEL_{tool.upper()}")
    if chosen:
        return chosen
    return next((m["id"] for m in entry.get("models") or () if m.get("tier") == "light"), None)


def wait(what: str, check, seconds: float, poll: float = 0.5):
    """The first truthy value of check() within `seconds`. Raises AssertionError."""
    deadline = time.monotonic() + seconds
    while True:
        if found := check():
            return found
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out after {seconds:g}s waiting for {what}")
        time.sleep(poll)


def redact(text: str) -> str:
    return _SECRET.sub("[redacted]", text)


def _private_json(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
    return path


def _read_auth(path: Path, key_env: str) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        if os.environ.get(key_env):
            return None
        raise AssertionError(f"No usable sign-in at {path} and {key_env} is unset ({type(exc).__name__})") from None


class Isolation:
    """One case's writable CLI state, and the environment that keeps the CLI inside it."""

    def __init__(self, tool: str, root: Path, cwd: Path, source_home: Path | None = None):
        self.tool, self.root, self.cwd = tool, root, cwd
        self.source = source_home or Path.home()
        self.secrets: list[Path] = []
        self.claude, self.codex, self.gemini = root / "claude", root / "codex", root / "gemini"

    def transcripts(self) -> Path:
        return {"claude": self.claude / "projects", "codex": self.codex / "sessions",
                "antigravity": self.gemini / "antigravity-cli" / "brain"}[self.tool]

    def prepare(self) -> None:
        """Seed config and the least auth material. Refresh tokens that rotate are left out of the copies."""
        self.cwd.mkdir(parents=True, exist_ok=True)
        getattr(self, f"_prepare_{self.tool}")()

    def _prepare_claude(self) -> None:
        moved = os.environ.get("CLAUDE_CONFIG_DIR")
        folder = Path(moved) if moved else self.source / ".claude"
        state = folder / ".claude.json" if moved else self.source / ".claude.json"
        auth = _read_auth(folder / ".credentials.json", "ANTHROPIC_API_KEY")
        if auth:
            oauth = {k: v for k, v in auth.get("claudeAiOauth", {}).items() if not k.startswith("refresh")}
            self.secrets.append(_private_json(self.claude / ".credentials.json", {"claudeAiOauth": oauth}))
        try:
            known = json.loads(state.read_text())
        except (OSError, ValueError):
            known = {}
        seed = {k: known[k] for k in ("oauthAccount", "userID", "lastOnboardingVersion") if k in known}
        self.secrets.append(_private_json(self.claude / ".claude.json", {
            **seed, "hasCompletedOnboarding": True, "theme": "dark",
            # An account can switch it on for every session, which would publish the test session.
            "remoteControlAtStartup": False,
        }))
        _private_json(self.claude / "settings.json", {"skipDangerousModePermissionPrompt": True})

    def _prepare_codex(self) -> None:
        folder = Path(os.environ.get("CODEX_HOME") or self.source / ".codex")
        auth = _read_auth(folder / "auth.json", "OPENAI_API_KEY")
        self.codex.mkdir(parents=True, exist_ok=True, mode=0o700)
        if auth:
            if isinstance(auth.get("tokens"), dict):
                auth["tokens"]["refresh_token"] = ""
            self.secrets.append(_private_json(self.codex / "auth.json", auth))
        (self.codex / "config.toml").write_text(
            'approval_policy = "never"\nsandbox_mode = "danger-full-access"\ncheck_for_update_on_startup = false\n'
        )

    def _prepare_antigravity(self) -> None:
        folder = Path(os.environ.get("AGENTOP_GEMINI_DIR") or self.source / ".gemini") / "antigravity-cli"
        ours = self.gemini / "antigravity-cli"
        # Google's refresh token doesn't rotate, and the access token lasts only an hour.
        auth = _read_auth(folder / "antigravity-oauth-token", "GEMINI_API_KEY")
        if auth:
            self.secrets.append(_private_json(ours / "antigravity-oauth-token", auth))
        # Carries over the choices the person already made in first-run setup, rather than making them here.
        try:
            onboarding = json.loads((folder / "cache" / "onboarding.json").read_text())
        except (OSError, ValueError):
            raise AssertionError("Finish Antigravity's first-run setup (run agy once) before this spec") from None
        _private_json(ours / "cache" / "onboarding.json", onboarding)
        _private_json(ours / "settings.json", {"trustedWorkspaces": [str(self.cwd)]})

    def environment(self, case: str) -> tuple[dict[str, str], list[str]]:
        """(variables to set, variables to remove) for every process of this case."""
        runtime = self.root / "xdg"
        folders = {f"XDG_{name}": runtime / name.lower() for name in
                   ("CONFIG_HOME", "DATA_HOME", "STATE_HOME", "RUNTIME_DIR", "CACHE_HOME")}
        folders["CLAUDE_CODE_TMPDIR"] = self.root / "claude-tmp"
        for folder in folders.values():
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        added = {
            **{k: str(v) for k, v in folders.items()},
            "CLAUDE_CONFIG_DIR": str(self.claude),
            "CODEX_HOME": str(self.codex),
            "AGENTOP_GEMINI_DIR": str(self.gemini),
            CASE_ENV: case,
            # A plain shell: the user's rc files and shell history stay out of it.
            "SHELL": "/bin/sh",
            "HISTFILE": "/dev/null",
            "DISABLE_AUTOUPDATER": "1",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
        }
        inherited = re.compile(r"CLAUDECODE|CLAUDE_|CODEX_|ANTIGRAVITY_|TMUX$|TMUX_PANE$|ENV$|BASH_ENV$")
        return added, [k for k in os.environ if inherited.match(k) and k not in added]

    def remove_secrets(self) -> None:
        for path in self.secrets:
            path.unlink(missing_ok=True)
        # The CLIs may rewrite or back up what they were given.
        for pattern in (".credentials.json*", ".claude.json*", "auth.json*", "*oauth*"):
            for path in self.root.rglob(pattern):
                if path.is_file() or path.is_symlink():
                    path.unlink(missing_ok=True)
        shutil.rmtree(self.claude / "backups", ignore_errors=True)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def conversations(agent, root: Path) -> dict[Path, list]:
    """Each transcript under root that the tool's own reader understands, with its messages."""
    found = {}
    for path in sorted(root.rglob("*.jsonl*")) if root.is_dir() else ():
        reader = agent.conversation_reader(path)
        if reader is None or "subagents" in path.parts or path.name.startswith("transcript_full"):
            continue
        try:
            found[path] = list(records(iter(lines(path)), dict(reader[1]), reader[0]))
        except OSError:
            continue
    return found


def replied(agent, root: Path, expected: str) -> Path | None:
    """The transcript where the assistant, not an echo of the prompt, wrote `expected`."""
    for path, messages in conversations(agent, root).items():
        if any(m.role == "assistant" and expected in m.text for m in messages):
            return path
    return None


def assert_fresh(agent, root: Path, before: Path, after: Path, old_marker: str) -> None:
    """The second reply is in another conversation without the first's text, and the first is still saved."""
    found = conversations(agent, root)
    assert after != before, "the reply after clear went into the same conversation"
    assert not any(old_marker in m.text for m in found[after]), "the new conversation still holds the old reply"
    assert before in found and any(old_marker in m.text for m in found[before]), "the saved conversation was lost"


def ready_check(agent, tool: str, screen, settle: float = 3, banner: bool = True):
    """A check for `wait`: the input line idle and empty for `settle` seconds; with `banner`, only once it has shown."""
    since = {"at": None}

    def check():
        shown = screen(escapes=True)
        if banner and since["at"] is None and BANNERS.get(tool, "") not in screen():
            return False
        if agent.input_problem(shown) is not None:
            since["at"] = None
            return False
        since["at"] = since["at"] or time.monotonic()
        return time.monotonic() - since["at"] >= settle

    return check


def identity(pid: int) -> tuple[int, float]:
    return pid, psutil.Process(pid).create_time()


def alive(who: tuple[int, float]) -> bool:
    try:
        process = psutil.Process(who[0])
        return process.create_time() == who[1] and process.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def marked(case: str) -> list[psutil.Process]:
    """Processes that inherited this case's environment, wherever they were reparented."""
    mine = {os.getpid(), *(p.pid for p in psutil.Process().parents())}
    found = []
    for process in psutil.process_iter():
        try:
            if process.pid not in mine and process.environ().get(CASE_ENV) == case and process.status() != psutil.STATUS_ZOMBIE:
                found.append(process)
        except psutil.Error:
            continue
    return found


def reap(case: str, seconds: float = 5.0) -> list[int]:
    """Terminate this case's leftover processes. Returns those that survived even SIGKILL."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for process in marked(case):
            try:
                process.send_signal(sig)
            except psutil.Error:
                pass
        deadline = time.monotonic() + seconds
        while marked(case) and time.monotonic() < deadline:
            time.sleep(0.1)
    return [p.pid for p in marked(case)]


def run_all(*steps) -> list[str]:
    """Run every cleanup step even when an earlier one fails; returns the failures."""
    failed = []
    for step in steps:
        try:
            step()
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{getattr(step, '__name__', 'cleanup')}: {type(exc).__name__}: {exc}")
    return failed
