"""A case's own copy of each agent CLI's state: the settings it needs, and the least sign-in material, removed afterwards."""

import json
import os
import re
import shutil
from pathlib import Path

# What the pane's shell prints when it waits for a command, so a screen shows that the agent has gone.
SHELL_PROMPT = "spec-shell$"
CASE_ENV = "AGENTOP_SPEC_CASE"
_SECRET = re.compile(
    r"https://claude\.ai/code/\S+|eyJ[\w-]+(?:\.[\w-]+)*|sk-[\w-]{8,}|ya29\.[\w.-]+|1//[\w-]+|(?i:bearer)\s+\S+"
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+|(?<![\w/-])[A-Za-z0-9_]{40,}"
)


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
    """One case's writable CLI state, and the environment that keeps the CLIs inside it."""

    def __init__(self, root: Path, cwd: Path, source_home: Path | None = None):
        self.root, self.cwd = root, cwd
        self.source = source_home or Path.home()
        self.secrets: list[Path] = []
        self.claude, self.codex, self.gemini = root / "claude", root / "codex", root / "gemini"

    def folder(self, tool: str) -> Path:
        return {"claude": self.claude, "codex": self.codex, "antigravity": self.gemini}[tool]

    def prepare(self, tool: str) -> None:
        """Seed one CLI's config and the least auth material. Refresh tokens that rotate are left out of the copies."""
        getattr(self, f"_prepare_{tool}")()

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
            raise AssertionError("Finish Antigravity's first-run setup (run agy once) before running the specs") from None
        _private_json(ours / "cache" / "onboarding.json", onboarding)
        _private_json(ours / "settings.json", {"trustedWorkspaces": [str(self.cwd / "antigravity")]})

    def trust(self, folder: Path) -> None:
        """Let Antigravity work in one more folder. The core answers the other CLIs' trust prompts."""
        settings = self.gemini / "antigravity-cli" / "settings.json"
        if settings.exists():
            data = json.loads(settings.read_text())
            data["trustedWorkspaces"].append(str(folder))
            settings.write_text(json.dumps(data))

    def environment(self, case: str) -> tuple[dict[str, str], list[str]]:
        """(variables to set, variables to remove) for every process of this case."""
        runtime = self.root / "xdg"
        folders = {f"XDG_{name}": runtime / name.lower() for name in
                   ("CONFIG_HOME", "DATA_HOME", "STATE_HOME", "RUNTIME_DIR", "CACHE_HOME")}
        folders["CLAUDE_CODE_TMPDIR"] = self.root / "claude-tmp"
        for folder in folders.values():
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        shell_rc = self.root / "shellrc"
        shell_rc.write_text(f"PS1='{SHELL_PROMPT} '\n")
        added = {
            **{k: str(v) for k, v in folders.items()},
            "CLAUDE_CONFIG_DIR": str(self.claude),
            "CODEX_HOME": str(self.codex),
            "AGENTOP_GEMINI_DIR": str(self.gemini),
            CASE_ENV: case,
            # A plain shell: the user's rc files and shell history stay out of it.
            "SHELL": "/bin/sh",
            "ENV": str(shell_rc),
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
