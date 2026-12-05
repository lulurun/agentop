"""Claude Code while it runs, and its session logs."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Optional

import psutil

from agentop.core.drivers.base import Driver
from agentop.core.conversation import TRANSCRIPT, Message, Reader, epoch, json_lines, texts

# ---------------------------------------------------------------- transcripts as conversations

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_NOISE = (
    "<local-command-",
    "<command-message>",
    "[Request interrupted",
    "<task-notification>",
    "Caveat:",
)


def _prompt(content) -> str:
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return ""
    text = _REMINDER.sub("", "\n".join(texts(content, ("text",)))).strip()
    command = _COMMAND.search(text)
    if command and text.startswith("<command-"):
        # A slash command: what was typed, not the expansion.
        args = _ARGS.search(text)
        return f"{command.group(1).strip()} {args.group(1).strip() if args else ''}".strip()
    if text.startswith(_NOISE):
        return ""
    return text


def messages(record: dict, context: dict) -> Iterator[Message]:
    """The prompt or reply in one record of a Claude Code session log."""
    kind = record.get("type")
    if kind not in ("user", "assistant") or record.get("isMeta"):
        return
    if record.get("isSidechain") and not context.get("sidechain"):
        return
    if record.get("isCompactSummary") or record.get("isApiErrorMessage"):
        return
    uuid = record.get("uuid")
    message = record.get("message") or {}
    if not uuid or not isinstance(message, dict):
        return
    if kind == "user":
        text = _prompt(message.get("content"))
        if text:
            context["turn"] = uuid
    else:
        text = "\n\n".join(texts(message.get("content"), ("text",))).strip()
    if text:
        yield Message(
            record=uuid,
            role=kind,
            text=text,
            at=epoch(record.get("timestamp")),
            session=record.get("sessionId"),
            project=record.get("cwd"),
            turn=context.get("turn"),
        )


_CURSOR_ON_PLACEHOLDER = re.compile(r"\x1b\[7m.\x1b\[0;2m")
# Under NO_COLOR the placeholder isn't dim at all, with a drawn cursor or the terminal's own.
_UNCOLOURED_PLACEHOLDER = re.compile(r'^(❯\xa0)(?:\x1b\[7mT\x1b\[0m|T)ry "[^\n]*"[ \t]*$', re.MULTILINE)
_COLOUR = re.compile(r"\x1b\[(?:\d+;)*(?:[349][0-7]|[34]8)[;m]")


def _sum_usage(records) -> Optional[dict]:
    """The usage of each assistant message, summed. A message written in several records counts once."""
    seen: set = set()
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }
    for obj in records:
        if obj.get("type") != "assistant":
            continue
        msg = obj.get("message")
        msg_id = msg.get("id") if isinstance(msg, dict) else None
        if not msg_id or msg_id in seen:
            continue
        seen.add(msg_id)
        usage = msg.get("usage") or {}
        for k in totals:
            value = usage.get(k)
            totals[k] += value if isinstance(value, int) else 0
    return totals if seen else None


def _selected(screen: str, option: str) -> bool:
    """Whether the menu cursor is on the line with option."""
    return any("❯" in line and option in line for line in screen.splitlines())


class ClaudeDriver(Driver):
    name = "claude"
    add_dir_flag = "--add-dir"

    # Shown under the input box, and not on the trust prompt.
    READY_MARKER = "shift+tab to cycle"
    clear_command = "/clear"

    def input_problem(self, screen: str) -> str | None:
        # An empty input draws the cursor over the placeholder's first letter, which alone isn't dim.
        if not _COLOUR.search(screen):
            screen = _UNCOLOURED_PLACEHOLDER.sub(r"\1", screen)
        return super().input_problem(_CURSOR_ON_PLACEHOLDER.sub("\x1b[2m", screen))

    prompt_mark = "❯"
    prompt_tail = re.compile(r"[─━]+")
    banner = "Claude Code v"
    TRUST_YES = "yes, i trust this folder"
    TRUST_DONE = "enter to confirm"

    def settle_command(self) -> None:
        # A prompt sent during the conversation switch can join the slash command.
        time.sleep(0.5)

    @property
    def config_dir(self) -> Path:
        """CLAUDE_CONFIG_DIR, as Claude Code itself reads it, else ~/.claude."""
        moved = os.environ.get("CLAUDE_CONFIG_DIR") if self._home is None else None
        return Path(moved).expanduser() if moved else self.home / ".claude"

    @property
    def launch_cmd(self) -> str:
        return "claude --dangerously-skip-permissions"

    def _build_cmd(self, base_cmd: str, params: dict) -> str:
        cmd = super()._build_cmd(base_cmd, params)
        return f"{cmd} --remote-control" if params.get("remote_control") else cmd

    def matches(self, proc_name: str, cmdline: str) -> bool:
        # Print mode answers one prompt and exits: a script's, or agentop's own
        # (ask), never a session to list.
        if {"-p", "--print"} & set(cmdline.split()[1:]):
            return False
        return super().matches(proc_name, cmdline)

    def new_session_id(self) -> str:
        return str(uuid.uuid4())

    def start_cmd(self, session_id: str) -> str:
        return f"{self.launch_cmd} --session-id {session_id}"

    def get_resume_cmd(self, session_id: str) -> str:
        return f"claude --resume {session_id} --dangerously-skip-permissions"

    # ------------------------------------------------------------------ transcripts

    def transcripts_root(self) -> Path:
        return self.config_dir / "projects"

    def conversation_reader(self, path: Path) -> tuple[Reader, dict] | None:
        if not TRANSCRIPT.search(path.name):
            return None
        # A subagent's log is a conversation too, one the main log leaves out.
        return messages, {"sidechain": self.side_conversation(path)}

    def side_conversation(self, path: Path) -> bool:
        return "subagents" in path.parts

    def delete_session(self, session_id: str) -> None:
        projects_dir = self.transcripts_root()
        for f in projects_dir.glob(f"*/{session_id}.jsonl"):
            f.unlink()
            return
        raise FileNotFoundError(f"Session {session_id} not found in ~/.claude/projects")

    def transcript_files(self, session_id: str, root: Optional[Path] = None) -> tuple[Optional[Path], list[Path]]:
        """The conversation log, and the folder of the same name beside it (subagents, tool results)."""
        projects_dir = root or self.transcripts_root()
        for log in projects_dir.glob(f"*/{session_id}.jsonl"):
            folder = log.with_suffix("")
            extra = sorted(p for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else []
            return log.parent, [log, *extra]
        return None, []

    def post_start_hook(self, tmux_session: str) -> None:
        """Accept Claude's trust / safety-check prompt, or stop as soon as Claude is ready.

        The ready marker is checked first, because a resumed conversation can
        have the word "trust" on screen.
        """
        from agentop.core.tmux import CapturePane, Session

        moved = False
        for tick in range(40):
            time.sleep(0.25)
            content = CapturePane.screen(tmux_session).lower()
            if self.READY_MARKER in content:
                return
            # Keys sent while the dialog is still drawing are dropped, and an
            # Enter on its default "No, exit" quits claude: press Enter only
            # once "Yes, I trust this folder" is shown selected.
            if self.TRUST_YES not in content or self.TRUST_DONE not in content:
                continue
            if _selected(content, self.TRUST_YES):
                Session.send_keys(tmux_session, "Enter")
                return
            if not moved or tick % 4 == 0:
                Session.send_keys(tmux_session, "Down")
                moved = True

    def token_usage(self, path: Path) -> Optional[dict]:
        if not TRANSCRIPT.search(path.name):
            return None
        try:
            return _sum_usage(json_lines(path))
        except OSError:
            return None

    def conversation_id(self, pid: int | None) -> str | None:
        """~/.claude/sessions/<pid>.json names the new session as soon as /clear runs.

        A launcher can wrap Claude Code in more processes of the same name, and the file is the innermost one's.
        """
        if not pid:
            return None
        try:
            chain = [pid, *(p.pid for p in psutil.Process(pid).children(recursive=True))]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            chain = [pid]
        for candidate in chain:
            try:
                meta = json.loads((self.config_dir / "sessions" / f"{candidate}.json").read_text())
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get("sessionId"):
                return meta["sessionId"]
        return None

