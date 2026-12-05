"""Codex while it runs, its threads, and its rollouts."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Optional

import psutil

from agentop.core.drivers.base import Driver
from agentop.core import tmux
from agentop.core.conversation import TRANSCRIPT, Message, Reader, epoch, json_lines, texts
from agentop.results import StartResult
from agentop.core.tmux import CapturePane

LOG = logging.getLogger(__name__)

# A folder name with these can't be written safely into codex's config.
_UNSAFE_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")

# tmux paste-buffer returning only confirms the paste was queued, not that
# codex's CLI has finished ingesting it from the pty. Sending Enter immediately
# races that ingestion for large prompts (e.g. the turn-1 role+brief message)
# and can submit before the paste lands, silently dropping it. A short settle
# delay scaled to payload size avoids that race.
_BASE_SETTLE_SECONDS = 0.5
_SETTLE_SECONDS_PER_KB = 0.05

# ---------------------------------------------------------------- transcripts as conversations

_NOISE = ("# AGENTS.md instructions",)
_TAGGED = re.compile(r"<([A-Za-z_][\w-]*)>.*</\1>", re.DOTALL)


def _injected(text: str) -> bool:
    """Text Codex adds to a user message: instructions, context, app events, each one whole tagged block."""
    return text.startswith(_NOISE) or _TAGGED.fullmatch(text) is not None


def messages(record: dict, context: dict) -> Iterator[Message]:
    """The prompt or reply in one record of a Codex rollout."""
    kind = record.get("type")
    payload = record.get("payload") or {}
    if kind == "session_meta":
        context["session"] = payload.get("id") or payload.get("session_id")
        context["project"] = payload.get("cwd")
        return
    if kind == "turn_context":
        context["turn"] = payload.get("turn_id")
        context["project"] = payload.get("cwd") or context.get("project")
        return
    if kind != "response_item" or payload.get("type") != "message":
        return
    role = payload.get("role")
    if role not in ("user", "assistant") or not payload.get("id"):
        return
    kinds = ("input_text",) if role == "user" else ("output_text",)
    parts = [t.strip() for t in texts(payload.get("content"), kinds)]
    text = "\n\n".join(t for t in parts if t and not (role == "user" and _injected(t)))
    if text:
        yield Message(
            record=payload["id"],
            role=role,
            text=text,
            at=epoch(record.get("timestamp")),
            session=context.get("session"),
            project=context.get("project"),
            turn=context.get("turn"),
        )


class CodexDriver(Driver):
    name = "codex"
    add_dir_flag = "--add-dir"
    # Codex boots its MCP servers first; a prompt sent sooner is dropped.
    boot_seconds = 20.0

    # Tolerance for matching process start time to thread created_at_ms (30 seconds)
    _START_TOLERANCE_MS = 30_000
    # Codex's own background processes, which share the name but are not agents.
    _HELPERS = ("app-server", "codex-code-mode-host")
    # The status line under the prompt: "<model> · <folder> · <thread name, or its first message cut with …>".
    _FOOTER_RE = re.compile(r"^\s*\S[^·\n]* · (?P<cwd>[~/][^·\n]*?) · (?P<name>[^·\n]+?)\s*$", re.MULTILINE)
    clear_command = "/clear"
    # The composer can still reject a command immediately after Stop.
    turn_end_settle = 1.0
    prompt_mark = "›"
    # The input line is closed by a rule above the status line.
    input_tail = re.compile(r"[─━]+|\S[^·]* · [~/][^·]*(?: · .*)?")
    prompt_tail = re.compile(r"\S[^·]* · [~/][^·]*(?: · .*)?")
    banner = ">_ OpenAI Codex"
    _RESUME_RE = re.compile(r"\bresume\s+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b")

    def __init__(self, home: Optional[Path] = None) -> None:
        super().__init__(home)
        # The last thread seen for each process, keyed by (pid, start time), since codex trims its log.
        self._threads: dict[tuple[int, float], str] = {}

    def matches(self, proc_name: str, cmdline: str) -> bool:
        if not super().matches(proc_name, cmdline):
            return False
        words = [word.split("/")[-1] for word in cmdline.split()]
        if any(helper in {*words, proc_name} for helper in self._HELPERS):
            return False
        # `codex exec` answers one prompt and exits: a script's, or agentop's
        # own (ask), never a session to list.
        after = words.index("codex") + 1 if "codex" in words else 1
        return words[after : after + 1] != ["exec"]

    @property
    def launch_cmd(self) -> str:
        return "codex --dangerously-bypass-hook-trust"

    def settle_paste(self, text: str) -> None:
        time.sleep(_BASE_SETTLE_SECONDS + _SETTLE_SECONDS_PER_KB * (len(text) / 1024))

    def settle_command(self) -> None:
        # Allow the TUI to switch composers before the next paste or browser input.
        time.sleep(_BASE_SETTLE_SECONDS)

    def start_session(self, cwd: str, short_name: str = "", params: dict | None = None, **kwargs) -> StartResult:
        """Pre-trust cwd before launching, otherwise codex's first-run 'Do you
        trust the contents of this directory?' prompt eats whatever gets typed
        next (e.g. a dialogue orchestrator's opening prompt, sent unattended).
        """
        self._pretrust_dir(cwd)
        return super().start_session(cwd, short_name, params, **kwargs)

    @property
    def dir(self) -> Path:
        moved = os.environ.get("CODEX_HOME") if self._home is None else None
        return Path(moved).expanduser() if moved else self.home / ".codex"

    def _pretrust_dir(self, cwd: str) -> None:
        """Mark cwd trusted in ~/.codex/config.toml, so codex starts without asking.

        cwd is a folder name, which can hold any character: it goes in as an escaped
        TOML string, or a name with a quote and a newline could add its own tables
        (an MCP server command, say). The file is appended to, not rewritten, so a
        symlinked config stays a symlink.
        """
        config_path = (self.dir / "config.toml")
        if not config_path.exists():
            return
        if _UNSAFE_PATH_CHARS.search(cwd):
            LOG.warning("Not pre-trusting %r for codex: the path has control or surrogate characters", cwd)
            return
        try:
            text = config_path.read_text()
            if cwd in (tomllib.loads(text).get("projects") or {}):
                return
            entry = f'\n[projects.{json.dumps(cwd, ensure_ascii=False)}]\ntrust_level = "trusted"\n'
            if tomllib.loads(text + entry).get("projects", {}).get(cwd) != {"trust_level": "trusted"}:
                raise ValueError("the entry wouldn't parse as this folder's trust setting")
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError, AttributeError) as exc:
            LOG.warning("Not pre-trusting %s for codex: %s", cwd, exc)
            return
        with open(config_path, "a") as f:
            f.write(entry)

    def _logged_thread_id(self, pid: int, start: float) -> Optional[str]:
        """The thread this process last logged about, from codex's own log.

        Codex tags each log line with `pid:{pid}:{uuid}` and the thread it concerns,
        so this follows /new and resumes. Lines from before the process started
        belong to an earlier process that had the same pid.
        """
        db_path = (self.dir / "logs_2.sqlite")
        if not db_path.exists():
            return None
        prefix = f"pid:{pid}:"
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2) as conn:
                row = conn.execute(
                    """
                    SELECT thread_id FROM logs
                    WHERE process_uuid >= ? AND process_uuid < ? AND thread_id IS NOT NULL AND ts >= ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (prefix, prefix[:-1] + ";", int(start) - 1),
                ).fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row else None

    def session_id_after(self, pid: int, started: float) -> Optional[str]:
        """Codex's log keeps which thread each process worked on, after it exits."""
        return self._logged_thread_id(pid, started)

    def conversation_id(self, pid: int | None) -> str | None:
        if not pid:
            return None
        try:
            start = psutil.Process(pid).create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None
        return self._logged_thread_id(pid, start) or self._footer_thread_id(pid)

    def _thread_id(self, pid: int) -> Optional[str]:
        """The thread a running codex works on: from its log, its pane's footer, else from `codex resume <id>`."""
        try:
            process = psutil.Process(pid)
            start = process.create_time()
            cmdline = " ".join(process.cmdline())
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None
        key = (pid, start)
        # A TUI on a shared app-server (Codex Desktop's) logs no thread ids, and moves to a new thread on /clear.
        found = self._logged_thread_id(pid, start) or self._footer_thread_id(pid)
        if not found:
            resumed = self._RESUME_RE.search(cmdline)
            found = self._threads.get(key) or (resumed.group(1) if resumed else None)
        if found:
            self._threads[key] = found
        return found

    def _footer_thread_id(self, pid: int) -> str | None:
        """The thread the footer of this process's tmux pane names, matched among threads in its folder."""
        pane = self._pane_of(pid)
        if not pane:
            return None
        footers = list(self._FOOTER_RE.finditer(CapturePane.screen(pane)))
        if not footers:
            return None
        cwd = str(Path(footers[-1]["cwd"].strip()).expanduser())
        name = footers[-1]["name"].strip()
        prefix = name[:-1].rstrip() if name.endswith("…") else None
        db_path = self.dir / "state_5.sqlite"
        if not db_path.exists():
            return None
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2) as conn:
                if prefix:
                    match, args = "substr(COALESCE(name, title, first_user_message), 1, ?) = ?", (len(prefix), prefix)
                else:
                    match, args = "COALESCE(name, title) = ?", (name,)
                row = conn.execute(
                    f"""
                    SELECT id FROM threads
                    WHERE cwd = ? AND (archived IS NULL OR archived = 0) AND {match}
                    ORDER BY COALESCE(recency_at_ms, updated_at_ms, created_at_ms) DESC
                    LIMIT 1
                    """,
                    (cwd, *args),
                ).fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row else None

    @staticmethod
    def _pane_of(pid: int) -> str | None:
        try:
            r = tmux.run("list-panes", "-a", "-F", "#{pane_pid} #{session_name}", text=True)
            chain = {pid} | {p.pid for p in psutil.Process(pid).parents()}
        except (*tmux._ERRORS, psutil.NoSuchProcess, psutil.AccessDenied):
            return None
        for line in r.stdout.splitlines() if r.returncode == 0 else []:
            pane_pid, _, name = line.partition(" ")
            if pane_pid.isdigit() and int(pane_pid) in chain:
                return name
        return None

    def _thread_by_id(self, thread_id: str) -> Optional[dict]:
        db_path = (self.dir / "state_5.sqlite")
        if not db_path.exists():
            return None
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT id, title, first_user_message, tokens_used, rollout_path, created_at_ms FROM threads WHERE id = ?",
                    (thread_id,),
                ).fetchone()
        except sqlite3.Error:
            return None
        return dict(row) if row else None

    def _find_thread(self, pid: int, cwd: str) -> Optional[dict]:
        """The thread this process works on, by its own record, else by cwd + start time."""
        thread_id = self._thread_id(pid)
        if thread_id:
            thread = self._thread_by_id(thread_id)
            if thread:
                return thread
        return self._thread_by_start(pid, cwd)

    def _thread_by_start(self, pid: int, cwd: str) -> Optional[dict]:
        """Query state_5.sqlite for the thread matching this process by cwd + start time.

        Returns a dict with title, first_user_message, tokens_used, rollout_path,
        or None if no close match is found.
        """
        db_path = (self.dir / "state_5.sqlite")
        if not db_path.exists():
            return None
        try:
            start_ms = int(psutil.Process(pid).create_time() * 1000)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.execute(
                    """
                    SELECT id, title, first_user_message, tokens_used, rollout_path, created_at_ms
                    FROM threads
                    WHERE archived IS NULL OR archived = 0
                    ORDER BY ABS(created_at_ms - ?) ASC
                    LIMIT 1
                    """,
                    (start_ms,),
                )
                row = cur.fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        if abs(row["created_at_ms"] - start_ms) > self._START_TOLERANCE_MS:
            return None
        return dict(row)

    def token_usage(self, path: Path) -> Optional[dict]:
        """The last running total in a rollout (its last `token_count` event).

        Codex counts cache reads and writes inside `input_tokens`; they are taken out here, as the other tools report them.
        """
        if not TRANSCRIPT.search(path.name) or not path.name.startswith("rollout-"):
            return None
        last: Optional[dict] = None
        try:
            for obj in json_lines(path):
                payload = obj.get("payload") or {}
                if obj.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == "token_count":
                    total = (payload.get("info") or {}).get("total_token_usage")
                    if total:
                        last = total
        except OSError:
            return None
        if not last:
            return None
        cached = last.get("cached_input_tokens", 0)
        written = last.get("cache_write_input_tokens", 0)
        return {
            "input_tokens": max(last.get("input_tokens", 0) - cached - written, 0),
            "output_tokens": last.get("output_tokens", 0),
            "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": last.get("cache_write_input_tokens", 0),
        }

    def cleared(self, screen: str) -> bool:
        """Also, the footer names no thread: a new one has none until its first prompt."""
        return super().cleared(screen) and not self._FOOTER_RE.search(screen)

    def get_resume_cmd(self, session_id: str) -> str:
        return f"codex resume {session_id}"

    def delete_session(self, session_id: str) -> None:
        db_path = (self.dir / "state_5.sqlite")
        if not db_path.exists():
            raise FileNotFoundError("Codex database not found")
        with sqlite3.connect(str(db_path), timeout=5) as conn:
            cur = conn.execute("UPDATE threads SET archived = 1 WHERE id = ?", (session_id,))
            if cur.rowcount == 0:
                raise FileNotFoundError(f"Session {session_id} not found in Codex database")
            conn.commit()

    # ------------------------------------------------------------------ transcripts

    def transcripts_root(self) -> Path:
        return self.dir

    def conversation_reader(self, path: Path) -> tuple[Reader, dict] | None:
        if not TRANSCRIPT.search(path.name) or not path.name.startswith("rollout-"):
            return None
        return messages, {}

    def transcript_files(self, session_id: str, root: Optional[Path] = None) -> tuple[Optional[Path], list[Path]]:
        """The thread's rollout log.

        Codex records where it is, but later compresses it (`.jsonl.zst`) or
        moves it to archived_sessions, so the rollout is also looked for by name.
        """
        home = self.transcripts_root()
        base = root or home
        thread = self._thread_by_id(session_id)
        if thread and thread.get("rollout_path"):
            recorded = Path(thread["rollout_path"])
            if recorded.is_relative_to(home):
                recorded = base / recorded.relative_to(home)
            if recorded.is_file():
                return recorded.parent, [recorded]
        found = sorted(
            path
            for folder in ("sessions", "archived_sessions")
            if (base / folder).is_dir()
            for path in (base / folder).rglob(f"rollout-*{session_id}.jsonl*")
            if path.is_file()
        )
        if not found:
            return None, []
        return (found[0].parent if len(found) == 1 else base), found

