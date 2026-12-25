"""Codex: running it in tmux, its threads and rollouts, models, quota and one-shot prompts."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
import tomllib
from collections.abc import Iterable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Optional

import psutil

from agentop.core import ScreenReading, StartResult, tmux
from agentop.core.conversation import TRANSCRIPT, Message, Reader, epoch, json_lines, texts
from agentop.core.tmux import CapturePane
from agentop.harnesses import screens, usage
from agentop.harnesses.base import (
    Harness,
    CliRunner,
    Model,
    ModelList,
    QuotaWindow,
    files_under,
    infer_tier,
    tail_records,
)
from agentop.harnesses.models import SavedSession, saved_session
from agentop.harnesses.transcript_index import CodexIndex, Lookup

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


def _usage_delta(total, previous, last):
    if previous is None:
        # A resumed or forked rollout can start with inherited totals.
        return {key: value for key, value in total.items() if value is not None and last.get(key) == value} or None
    delta = {key: value - previous[key] for key, value in total.items()
             if value is not None and previous.get(key) is not None}
    if delta and not any(delta.values()):
        return {}
    if any(value < 0 for value in delta.values()):
        return None
    # With last-request counters, detect gaps instead of treating several requests as one.
    return {key: value for key, value in delta.items()
            if last.get(key) in (None, value)} or None


# Only the end of a rollout is read: the newest record is wanted, and rollouts grow to megabytes.
_TAIL_BYTES = 256 * 1024
_ROLLOUTS_READ = 12


def _latest_rate_limits(sessions: Path) -> Optional[dict]:
    """The newest `rate_limits` with a usage window, from the latest rollouts. A rollout records other limits too (`premium`), with none."""
    try:
        days = sorted((d for d in sessions.glob("*/*/*") if d.is_dir()), reverse=True)[:3]
        files = sorted((f for d in days for f in d.glob("rollout-*.jsonl")), key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in files[:_ROLLOUTS_READ]:
        try:
            with path.open("rb") as fh:
                fh.seek(max(0, path.stat().st_size - _TAIL_BYTES))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                limits = (json.loads(line).get("payload") or {}).get("rate_limits") or {}
            except ValueError:
                continue
            if isinstance(limits, dict) and (limits.get("primary") or limits.get("secondary")):
                return limits
    return None


class _Usage:
    """The last running total of a rollout's records."""

    def __init__(self):
        self.last: dict | None = None

    @staticmethod
    def _total(record: dict) -> dict | None:
        payload = record.get("payload") or {}
        if record.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == "token_count":
            return (payload.get("info") or {}).get("total_token_usage") or None
        return None

    def add(self, record: dict) -> None:
        self.last = self._total(record) or self.last

    def result(self, pending: list[dict]) -> dict | None:
        """The usage with `pending` counted too, without keeping them."""
        last = self.last
        for record in pending:
            last = self._total(record) or last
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


_DIALOGS = (
    ("trust", re.compile(r"Trust this folder\?|Do you trust the contents|Trust and continue", re.IGNORECASE)),
    ("sign_in", re.compile(r"Sign in with ChatGPT", re.IGNORECASE)),
    ("plan", re.compile(r"Implement this plan\?", re.IGNORECASE)),
    ("permission", re.compile(r"Would you like to (?:run|make|grant|allow)|needs your approval|Allow .*\?", re.IGNORECASE)),
    ("question", re.compile(r"enter to (?:submit|select)|Question \d", re.IGNORECASE)),
)
_OPTION = re.compile(r"[›>] \d+\. ")
_LIMIT = re.compile(r"■ You(?:['’]ve| have) (?:hit|reached) your usage limit", re.IGNORECASE)
_SIGNED_OUT = re.compile(r"■ .*\bsign in again", re.IGNORECASE)
_RESETS = re.compile(r"try again at (.+?[ap]m)\b", re.IGNORECASE)
# "• Working (5s • esc to interrupt)", cut anywhere on a narrow pane.
_WORKING = re.compile(r"• \S.* \((?:\d+[hms] ?)+(?: • |$|…)")
_BACKGROUND = re.compile(r"\d+ background terminals? running")


class CodexHarness(Harness):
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

    ticks = True

    def read_screen(self, screen: str) -> ScreenReading:
        lines = screens.lines_of(screen)
        top = self._input_line(lines)
        if top is None:
            option = next((at for at in range(len(lines) - 1, -1, -1) if _OPTION.match(lines[at])), None)
            if option is None or screens.key_help(lines, screens.width_of(lines)) is None:
                return ScreenReading()
            # The question stands above its options, below the prompt or activity line it interrupts.
            start = next((at + 1 for at in range(option - 1, -1, -1) if re.match(r"›|•|\s*▸|\s*>_", lines[at])), 0)
            return screens.dialog(_DIALOGS, lines[start:])
        body = lines[:top]
        for line in body[-4:]:
            if _WORKING.match(line):
                return ScreenReading(working=True, timer=True, input=True, excerpt=screens.excerpt([line]))
        entry = screens.last_entry(body, lambda line: re.match(r"[›•■⚠] |\s*▸ ", line) is not None,
                                   lambda line: _BACKGROUND.search(line) is not None)
        said = " ".join(" ".join(entry).split())
        if _LIMIT.match(said):
            resets = _RESETS.search(said)
            return ScreenReading(limit="entry", resets=resets and resets[1], input=True, excerpt=screens.excerpt([said]))
        if _SIGNED_OUT.match(said):
            return ScreenReading(dialog="sign_in", input=True, excerpt=screens.excerpt([said]))
        waits = [line for line in body[-3:] if _BACKGROUND.search(line)]
        return ScreenReading(background=bool(waits), input=True, excerpt=screens.excerpt(waits or ["›"]))

    @staticmethod
    def _input_line(lines: list[str]) -> int | None:
        """Where the input line is, or the rule above it: closed by a rule or the status line, unlike a dialog's option."""
        for at in range(len(lines) - 1, -1, -1):
            if not lines[at].startswith("›"):
                continue
            ruled = at > 0 and screens.is_rule(lines[at - 1])
            closed = any(screens.is_rule(line) or CodexHarness.prompt_tail.fullmatch(line.strip()) for line in lines[at + 1:])
            return (at - 1 if ruled else at) if closed and (ruled or not _OPTION.match(lines[at])) else None
        return None

    def __init__(self, home: Optional[Path] = None) -> None:
        super().__init__(home)
        # The last thread seen for each process, keyed by (pid, start time), since codex trims its log.
        self._threads: dict[tuple[int, float], str] = {}
        self._lookup = Lookup()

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

    no_subagents_flags = "-c features.multi_agent=false -c agents.enabled=false"

    @property
    def launch_cmd(self) -> str:
        return "codex --dangerously-bypass-hook-trust --dangerously-bypass-approvals-and-sandbox"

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
                rows = conn.execute(
                    """
                    SELECT thread_id FROM logs
                    WHERE process_uuid >= ? AND process_uuid < ? AND thread_id IS NOT NULL AND ts >= ?
                    GROUP BY thread_id
                    ORDER BY MAX(id) DESC
                    """,
                    (prefix, prefix[:-1] + ";", int(start) - 1),
                ).fetchall()
        except sqlite3.Error:
            return None
        threads = [row[0] for row in rows]
        # Codex also logs internal threads (such as the one naming the session), which it keeps no record of.
        return next((t for t in threads if self._thread_by_id(t)), threads[0] if threads else None)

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
            chain = {pid} | {p.pid for p in psutil.Process(pid).parents()}
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None
        panes = tmux.first_panes("#{pane_pid}") or {}
        return next((name for name, pane_pid in panes.items() if int(pane_pid) in chain), None)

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

    @staticmethod
    def _is_rollout(path: Path) -> bool:
        return bool(TRANSCRIPT.search(path.name)) and path.name.startswith("rollout-")

    def token_usage(self, path: Path) -> Optional[dict]:
        """The last running total in a rollout (its last `token_count` event).

        Codex counts cache reads and writes inside `input_tokens`; they are taken out here, as the other tools report them.
        """
        if not self._is_rollout(path):
            return None
        summary = _Usage()
        try:
            for record in json_lines(path):
                summary.add(record)
        except OSError:
            return None
        return summary.result([])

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

    def find_transcripts(self, session_ids: list[str]) -> dict[str, list[Path]]:
        root = self.transcripts_root()
        return self._lookup.find(root, lambda folders: CodexIndex(folders, root, root, self._recorded_rollouts), session_ids)

    def transcript_index(self, folders, root: Path) -> CodexIndex:
        return CodexIndex(folders, root, self.transcripts_root(), self._recorded_rollouts)

    def _recorded_rollouts(self, thread_ids: Iterable[str]) -> dict[str, str]:
        """Where the database says each of these threads' rollouts is, read over one connection."""
        ids = list(thread_ids)
        db_path = self.dir / "state_5.sqlite"
        if not ids or not db_path.exists():
            return {}
        found = {}
        try:
            with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)) as conn:
                for start in range(0, len(ids), 500):
                    some = ids[start:start + 500]
                    marks = ",".join("?" * len(some))
                    found.update(conn.execute(f"SELECT id, rollout_path FROM threads WHERE id IN ({marks})", some))
        except sqlite3.Error:
            return {}
        return {thread: path for thread, path in found.items() if path}

    builtin_models = (
        Model("GPT-6-Luna", "gpt-6-luna", "light"),
        Model("GPT-6.1-Terra", "gpt-6.1-terra", "standard"),
        Model("GPT-6.2-Sol", "gpt-6.2-sol", "complex"),
    )

    def list_models(self, run: CliRunner) -> ModelList:
        """The catalogue `codex debug models` prints (its cached copy of the server's), less hidden models."""
        stdout = run(["debug", "models"], None)
        start = stdout.find("{")
        try:
            data = json.loads(stdout[start:]) if start >= 0 else None
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            raise RuntimeError(f"codex debug models printed no catalogue: {stdout.strip()[:120]!r}")
        entries = [m for m in data["models"] if isinstance(m, dict) and m.get("slug") and m.get("visibility") != "hide"]
        entries.sort(key=lambda m: m.get("priority") if isinstance(m.get("priority"), (int, float)) else 1e9)
        models = tuple(
            Model(str(m.get("display_name") or m["slug"]), str(m["slug"]),
                  infer_tier(str(m.get("display_name") or ""), str(m.get("description") or "")),
                  description=str(m.get("description") or ""))
            for m in entries
        )
        if not models:
            raise RuntimeError("codex listed no models")
        return ModelList(models, source="codex debug models", default=self.configured_model())

    def configured_model(self) -> Optional[str]:
        try:
            with (self.dir / "config.toml").open("rb") as f:
                model = tomllib.load(f).get("model")
        except (OSError, tomllib.TOMLDecodeError):
            return None
        return model if isinstance(model, str) and model else None

    def quota(self) -> Optional[list[QuotaWindow]]:
        """From the newest rollout that recorded Codex's limits; a window past its reset counts as unused."""
        limits = _latest_rate_limits(self.dir / "sessions")
        if limits is None:
            return None
        now = time.time()
        windows = []
        for key in ("primary", "secondary"):
            window = limits.get(key)
            if not isinstance(window, dict) or not isinstance(window.get("used_percent"), (int, float)):
                continue
            minutes = window.get("window_minutes") or 0
            resets = window.get("resets_at")
            name = "5h" if minutes == 300 else "weekly" if minutes == 10080 else f"{minutes}m"
            used = 0.0 if isinstance(resets, (int, float)) and resets < now else float(window["used_percent"])
            windows.append(QuotaWindow(name, used, resets))
        return windows or None

    # ------------------------------------------------------------------ one-shot prompts

    # The fast, cheap model is plenty for summaries.
    ask_model = "gpt-6-luna"

    def ask_cmd(self, system: str, model: Optional[str] = None) -> list[str]:
        # --ephemeral writes no rollout, so an answer never becomes a session to
        # archive. --ignore-user-config skips the user's MCP servers and
        # settings (sign-in still comes from ~/.codex), and with the shell tool
        # off the model can only answer. The system prompt goes in as the
        # developer instructions, a TOML string.
        return [
            "codex",
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--sandbox",
            "read-only",
            "--color",
            "never",
            "--model",
            model or self.ask_model,
            "-c",
            "model_reasoning_effort=low",
            "-c",
            "features.shell_tool=false",
            "-c",
            f"developer_instructions={json.dumps(system, ensure_ascii=False)}",
            "-",
        ]

    def skills_dir(self) -> Path:
        return self.dir / "skills"

    def request_usage(self, path: Path) -> list[dict]:
        fields = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
        samples, seen = [], set()
        previous = previous_at = None
        model = None
        for record in json_lines(path):
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            if record.get("type") == "turn_context":
                model = payload.get("model")
            if record.get("type") != "event_msg" or payload.get("type") != "token_count":
                continue
            info = payload.get("info")
            if not isinstance(info, dict):
                continue
            total, last = ({key: usage.count(row.get(key)) for key in fields} if isinstance(row, dict) else {}
                           for row in (info.get("total_token_usage"), info.get("last_token_usage")))
            at = epoch(record.get("timestamp"))
            sample = usage.sample(("codex", record.get("timestamp"), total), at, model)
            if sample["id"] in seen:
                continue
            seen.add(sample["id"])
            delta = _usage_delta(total, previous, last)
            if delta == {}:
                continue
            input_tokens, read, write, output = ((delta or {}).get(key) for key in fields)
            uncached = input_tokens - read - write if None not in (input_tokens, read, write) else None
            kind = ("unavailable" if delta is None else "request" if input_tokens is not None
                    and input_tokens == last.get("input_tokens") else "cumulative_interval")
            sample.update(kind=kind, total_input_tokens=input_tokens, cache_read_input_tokens=read,
                          cache_write_input_tokens=write, output_tokens=output,
                          uncached_input_tokens=usage.count(uncached))
            if kind == "cumulative_interval":
                sample["interval_started_at"] = previous_at
            samples.append(sample)
            if total:
                previous, previous_at = total, at
        return samples

    def context_tokens(self, path: Path) -> tuple[int, int] | None:
        """The last turn's input (it includes the cache) and output, against the window codex records."""
        for record in reversed(tail_records(path)):
            payload = record.get("payload") or {}
            if record.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            info = payload.get("info") or {}
            last, window = info.get("last_token_usage") or {}, info.get("model_context_window")
            if last and window:
                return (last.get("input_tokens") or 0) + (last.get("output_tokens") or 0), int(window)
        return None

    def archive_files(self, root: Path) -> Iterator[Path]:
        """The rollouts, live and archived. Not codex's databases, logs, or config."""
        yield from files_under(root / "sessions")
        yield from files_under(root / "archived_sessions")

    def get_saved_sessions(self, limit: int = 20) -> list[SavedSession]:
        db_path = (self.dir / "state_5.sqlite")
        if not db_path.exists():
            return []
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT id, title, first_user_message, cwd, updated_at_ms, created_at_ms
                    FROM threads
                    WHERE archived IS NULL OR archived = 0
                    ORDER BY COALESCE(updated_at_ms, created_at_ms) DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        except sqlite3.Error:
            return []
        result = []
        for row in rows:
            title = row["title"] or row["first_user_message"] or None
            ts_ms = row["updated_at_ms"] or row["created_at_ms"] or 0
            title = title[:80] + ("…" if len(title) > 80 else "") if title else None
            result.append(saved_session(self.name, row["id"], title, row["cwd"], ts_ms / 1000))
        return result

    def get_session_meta(self, pid: int, cwd: str) -> dict:
        """From the one thread _find_thread finds: session_id, title, and token usage."""
        thread = self._find_thread(pid, cwd)
        meta: dict = {}
        if not thread:
            return meta
        if thread.get("id"):
            meta["session_id"] = thread["id"]
        title = thread.get("title")
        if not title:
            first_msg = (thread.get("first_user_message") or "").strip()
            if first_msg:
                title = first_msg[:80] + ("…" if len(first_msg) > 80 else "")
        if title:
            meta["ai_title"] = title
        if thread.get("rollout_path"):
            path = Path(thread["rollout_path"])
            token_usage = None
            if path.is_file() and self._is_rollout(path):
                try:
                    token_usage = self._live.read(pid, path, _Usage)
                except OSError:
                    pass
            if token_usage:
                meta["token_usage"] = token_usage
        return meta
