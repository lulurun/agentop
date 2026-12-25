"""Claude Code: running it in tmux, its session logs, models and one-shot prompts."""
from __future__ import annotations

import json
import os
import re
import socket
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Optional

import psutil

from agentop.core import ScreenReading
from agentop.core.conversation import (
    TRANSCRIPT,
    Message,
    Reader,
    epoch,
    json_lines,
    texts,
)
from agentop.core.tmux import CapturePane, Session
from agentop.harnesses import screens, usage
from agentop.harnesses.base import (
    CliRunner,
    Harness,
    Model,
    ModelList,
    files_under,
    infer_tier,
    tail_records,
)
from agentop.harnesses.models import SavedSession, saved_session
from agentop.harnesses.transcript_index import ClaudeIndex, Lookup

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


_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


class _Summary:
    """The last title, and the usage of each assistant message, summed. A message written in several records counts once."""

    def __init__(self):
        self.title = None
        self.seen: set = set()
        self.totals = dict.fromkeys(_USAGE_KEYS, 0)

    def add(self, record: dict) -> None:
        if record.get("type") == "ai-title":
            self.title = record.get("aiTitle")
        else:
            self._add_usage(record, self.seen, self.totals)

    def _add_usage(self, record: dict, seen: set, totals: dict) -> None:
        if record.get("type") != "assistant":
            return
        msg = record.get("message")
        msg_id = msg.get("id") if isinstance(msg, dict) else None
        if not msg_id or msg_id in self.seen or msg_id in seen:
            return
        usage = msg.get("usage") or {}
        counted = [(k, v) for k in _USAGE_KEYS if isinstance(v := usage.get(k), int)]
        seen.add(msg_id)
        for k, value in counted:
            totals[k] += value

    def result(self, pending: list[dict]) -> tuple[str | None, dict | None]:
        """(title, usage) with `pending` counted too, without keeping them."""
        title, seen, totals = self.title, set(), dict(self.totals)
        for record in pending:
            if record.get("type") == "ai-title":
                title = record.get("aiTitle")
            else:
                self._add_usage(record, seen, totals)
        return title, totals if self.seen or seen else None


def _sum_usage(records) -> dict | None:
    summary = _Summary()
    for record in records:
        summary.add(record)
    return summary.result([])[1]


def _selected(screen: str, option: str) -> bool:
    """Whether the menu cursor is on the line with option."""
    return any("❯" in line and option in line for line in screen.splitlines())


def _initialize_models(stdout: str) -> tuple[tuple[Model, ...], Optional[str]]:
    """(models, default model) from the initialize response, the "default" entry folded into the model it resolves to."""
    for line in stdout.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or message.get("type") != "control_response":
            continue
        response = message.get("response") or {}
        if response.get("subtype") != "success":
            raise RuntimeError(f"claude refused initialize: {str(response.get('error') or response)[:200]}")
        found: dict[str, Model] = {}
        default = None
        for entry in (response.get("response") or {}).get("models") or []:
            value = str(entry.get("value") or "").strip()
            resolved = str(entry.get("resolvedModel") or value).strip()
            if not resolved:
                continue
            if value == "default":
                default = resolved
                continue
            label = str(entry.get("displayName") or resolved)
            description = str(entry.get("description") or "")
            aliases = tuple(a for a in (value,) if a and a != resolved)
            if resolved in found:
                old = found[resolved]
                found[resolved] = Model(old.label, old.id, old.tier, old.aliases + aliases, old.description)
            else:
                found[resolved] = Model(label, resolved, infer_tier(label, description), aliases, description)
        if not found:
            raise RuntimeError("claude listed no models")
        return tuple(found.values()), default
    raise RuntimeError("claude gave no initialize response")


_DIALOGS = (
    ("trust", re.compile(r"❯ (?:No, .*?Yes|Yes), I trust|Yes, I trust .*❯|❯ Yes, trust", re.IGNORECASE)),
    ("imports", re.compile(r"Yes, allow external imports", re.IGNORECASE)),
    ("sign_in", re.compile(r"Select login method|Paste code here", re.IGNORECASE)),
    ("startup", re.compile(r"Yes, I accept|Do you want to use this API key", re.IGNORECASE)),
    ("plan", re.compile(r"Would you like to proceed\?.*(?:auto mode|approve edits|Tell Claude what to change|keep planning)",
                        re.IGNORECASE)),
    ("permission", re.compile(r"(?:Do|Would) you (?:want|like) to .*\?.*❯? ?\d\. (?:Yes|No)\b", re.IGNORECASE)),
    ("question", re.compile(r"enter to select", re.IGNORECASE)),
)
# Claude Code's own error lines, each the whole start of an entry.
_LIMIT = re.compile(r"You've (?:hit|reached) your .*?limit|You're out of usage credits|Your org is out of usage", re.IGNORECASE)
_SIGNED_OUT = re.compile(r"(?:Login reached its time limit|Not logged in|OAuth token has expired|Invalid API key)\b.*/login",
                         re.IGNORECASE)
_BANNER = re.compile(r"\s*⚠ Usage limit reached", re.IGNORECASE)
_RESETS = re.compile(r"resets (.+?[ap]m(?: \([\w/+-]+\))?)", re.IGNORECASE)
# "✶ Brewing… (17s · ↓ 9 tokens)": the spinner of a running turn; a finished one has no "…".
_SPINNER = re.compile(r"[^\w\s]\s\S.*…(?P<timer> \((?:\d+[hms] ?)+)?")
_INTERRUPT = re.compile(r"· esc to in\w*(?:…|$| )")
_BACKGROUND = re.compile(r"· \d+ (?:shell|monitor|task|agent)s?\b|^\s*◯ ")
_BACKGROUND_NOTE = re.compile(r"\S Waiting for \d+ .*\bto finish|\S .*· \d+ \w+ still running")
_LIMIT_NOTE = re.compile(r"\S (?:Usage limit reached|Automatic continue cancelled)")


class ClaudeHarness(Harness):
    name = "claude"
    add_dir_flag = "--add-dir"

    # Shown under the input box, and not on the trust prompt.
    READY_MARKER = "shift+tab to cycle"
    clear_command = "/clear"

    def __init__(self, home: Optional[Path] = None) -> None:
        super().__init__(home)
        self._lookup = Lookup()

    ticks = True

    def read_screen(self, screen: str) -> ScreenReading:
        lines = screens.lines_of(screen)
        rules = [at for at, line in enumerate(lines) if screens.is_rule(line)]
        # The input line stands between two rules; a dialog takes its place, so quoted dialogs have it below them.
        top = next((at for at in reversed(rules) if at + 1 < len(lines) and lines[at + 1].startswith("❯")), None)
        end = next((at for at in rules if top is not None and at > top), None)
        if top is None or end is None:
            shown = lines[rules[-1] + 1:] if rules else lines
            if screens.key_help(shown, screens.width_of(lines)) is None or not any(re.match(r"\s*❯ ", line) for line in shown):
                return ScreenReading()
            return screens.dialog(_DIALOGS, shown)
        body, foot = lines[:top], lines[end + 1:]

        spinner = next((found for line in body[-6:] if (found := _SPINNER.match(line))), None)
        interrupt = next((line for line in foot if _INTERRUPT.search(line)), None)
        if interrupt or (spinner and spinner["timer"]):
            shown = [spinner[0].rstrip() + (")" if spinner["timer"] else "")] if spinner else [interrupt]
            return ScreenReading(working=True, timer=bool(spinner and spinner["timer"]), input=True,
                                 excerpt=screens.excerpt(shown))
        entry = screens.last_entry(body, lambda line: re.match(r"❯ |● |⏺ |\s*⎿ ", line) is not None,
                                   lambda line: _LIMIT_NOTE.match(line) is not None)
        said = " ".join(" ".join(entry).split()).removeprefix("⎿ ")
        limited, banner = _LIMIT.match(said), [line for line in foot if _BANNER.match(line)]
        if limited or banner:
            resets = _RESETS.search(said if limited else " ".join(" ".join(foot).split()))
            shown = said[:resets.end() if resets else limited.end()] if limited else screens.excerpt(banner)
            return ScreenReading(limit="banner" if banner else "entry", resets=resets and resets[1], input=True, excerpt=shown)
        if _SIGNED_OUT.match(said):
            return ScreenReading(dialog="sign_in", input=True, excerpt=_SIGNED_OUT.match(said)[0])
        waits = [line for line in foot if _BACKGROUND.search(line)] + [
            line for line in body[-4:] if _BACKGROUND_NOTE.match(line)]
        return ScreenReading(background=bool(waits), input=True, excerpt=screens.excerpt(waits[:1] or foot[:1] or ["❯"]))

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

    no_subagents_flags = "--disallowedTools Agent,Task,Workflow"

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

    def find_transcripts(self, session_ids: list[str]) -> dict[str, list[Path]]:
        root = self.transcripts_root()
        return self._lookup.find(root, lambda folders: ClaudeIndex(folders, root), session_ids)

    def transcript_index(self, folders, root: Path) -> ClaudeIndex:
        return ClaudeIndex(folders, root)

    def post_start_hook(self, tmux_session: str) -> None:
        """Accept Claude's trust / safety-check prompt, or stop as soon as Claude is ready.

        The ready marker is checked first, because a resumed conversation can
        have the word "trust" on screen.
        """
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

    builtin_models = (
        Model("Haiku 5.5", "claude-haiku-5-5", "light"),
        Model("Sonnet 5.5", "claude-sonnet-5-5", "standard"),
        Model("Opus 5.5", "claude-opus-5-5", "complex"),
    )

    def list_models(self, run: CliRunner) -> ModelList:
        # The SDK's initialize control request answers with the model picker's list
        # and runs no turn: with stdin closed after it, nothing is sent to a model.
        request = {"type": "control_request", "request_id": "agentop-models", "request": {"subtype": "initialize"}}
        stdout = run(
            ["--print", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             "--no-session-persistence", "--strict-mcp-config", "--tools", ""],
            json.dumps(request) + "\n",
        )
        models, default = _initialize_models(stdout)
        return ModelList(models, source="claude initialize control request", default=default)
    context_window = 200_000

    def skills_dir(self) -> Path:
        return self.config_dir / "skills"

    # The cheapest model is plenty for summaries.
    ask_model = "haiku"

    def ask_cmd(self, system: str, model: Optional[str] = None) -> list[str]:
        return [
            "claude",
            "--print",
            "--model",
            model or self.ask_model,
            "--no-session-persistence",
            "--tools",
            "",
            "--system-prompt",
            system,
            "--output-format",
            "json",
        ]

    def ask_answer(self, stdout: str) -> str:
        # Hooks may print before the result: it is the last line.
        lines = [line for line in stdout.splitlines() if line.strip()]
        try:
            result = json.loads(lines[-1])
        except (IndexError, ValueError):
            raise RuntimeError(f"claude printed no result: {stdout.strip()[:200]!r}") from None
        if result.get("is_error"):
            raise RuntimeError(f"claude: {str(result.get('result') or result.get('subtype'))[:200]}")
        return str(result.get("result") or "").strip()

    def archive_files(self, root: Path) -> Iterator[Path]:
        """Every session log and the folders beside them. Not Claude Code's own memory notes."""
        for path in files_under(root):
            parts = path.relative_to(root).parts
            if len(parts) > 2 and parts[1] == "memory":
                continue
            yield path

    def searchable(self, relative: Path) -> bool:
        """Only the main conversations, `<project>/<session>.jsonl`: not subagents or tool output."""
        return len(relative.parts) == 2

    def memory_folder(self, session_id: str | None, cwd: str | None) -> Optional[Path]:
        """`memory/` in the project folder holding the session's log, else in the one named after cwd."""
        project = None
        if session_id:
            project, _ = self.transcript_files(session_id)
        if project is None and cwd:
            # Claude Code's own naming, which is only a guess before the first log
            # exists: the log's folder is the one it really uses.
            project = self.transcripts_root() / re.sub(r"[^A-Za-z0-9]", "-", cwd)
        folder = project / "memory" if project else None
        return folder if folder and folder.is_dir() else None

    def get_saved_sessions(self, limit: int = 20) -> list[SavedSession]:
        projects_dir = self.transcripts_root()
        if not projects_dir.exists():
            return []
        sessions = []
        for proj_dir in projects_dir.iterdir():
            if not proj_dir.is_dir():
                continue
            for f in proj_dir.glob("*.jsonl"):
                title = None
                cwd = None
                try:
                    with open(f) as fp:
                        for line in fp:
                            try:
                                obj = json.loads(line)
                                t = obj.get("type")
                                if t == "ai-title" and not title:
                                    title = obj.get("aiTitle")
                                if t in ("system", "user") and not cwd:
                                    cwd = obj.get("cwd")
                            except json.JSONDecodeError:
                                continue
                            if title and cwd:
                                break
                except OSError:
                    continue
                sessions.append(saved_session(self.name, f.stem, title, cwd, f.stat().st_mtime))
        sessions.sort(key=lambda x: x["last_active"], reverse=True)
        return sessions[:limit]

    def request_usage(self, path: Path) -> list[dict]:
        samples = {}
        for record in json_lines(path):
            if record.get("type") != "assistant" or record.get("isSidechain"):
                continue
            msg = record.get("message")
            if not isinstance(msg, dict) or msg.get("model") == "<synthetic>":
                continue
            msg_id = msg.get("id")
            if not isinstance(msg_id, str) or not msg_id:
                at = epoch(record.get("timestamp"))
                missing = usage.sample(("claude_missing_id", at), at, msg.get("model"), kind="unavailable")
                samples[missing["id"]] = missing
                continue
            counts = msg.get("usage")
            if not isinstance(counts, dict):
                counts = {}
            previous = samples.get(msg_id, {})
            fields = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
            measured = [usage.count(counts.get(field)) for field in fields]
            uncached, read, write, output = (value if value is not None else previous.get(field)
                                             for value, field in zip(measured, usage.FIELDS))
            at = previous.get("at")
            inputs = (uncached, read, write)
            samples[msg_id] = usage.sample(
                ("claude", msg_id), at if at is not None else epoch(record.get("timestamp")),
                msg.get("model") or previous.get("model"),
                kind="unavailable" if all(value is None for value in (*inputs, output)) else "request",
                uncached_input_tokens=uncached, cache_read_input_tokens=read, cache_write_input_tokens=write,
                output_tokens=output,
                total_input_tokens=sum(inputs) if None not in inputs else None)
        return list(samples.values())

    def context_tokens(self, path: Path) -> tuple[int, int] | None:
        """The last assistant message's input, cached or not, plus its output."""
        for record in reversed(tail_records(path)):
            msg = record.get("message") if record.get("type") == "assistant" else None
            usage = msg.get("usage") if isinstance(msg, dict) else None
            if isinstance(usage, dict):
                used = sum(usage.get(k) or 0 for k in (
                    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
                window = 1_000_000 if "[1m]" in str(msg.get("model") or "") else self.context_window
                return used, window
        return None

    def get_session_meta(self, pid: int, cwd: str) -> dict:
        """From ~/.claude/sessions/<pid>.json (session ID, remote control) and the transcript (title, usage)."""
        try:
            meta = json.loads((self.config_dir / "sessions" / f"{pid}.json").read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(meta, dict):
            return {}
        result: dict = {}
        bridge_id = meta.get("bridgeSessionId")
        if bridge_id:
            hostname = socket.gethostname()
            raw = bridge_id.replace("session_", "")
            remote_name = f"{hostname}-{raw[:4]}-{raw[4:8]}" if len(raw) >= 8 else f"{hostname}-{raw}"
            result.update(
                {
                    "bridge_session_id": bridge_id,
                    "bridge_url": f"https://claude.ai/code/{bridge_id}",
                    "remote_name": remote_name,
                    "claude_status": meta.get("status"),
                }
            )
        session_id = meta.get("sessionId")
        if not session_id:
            return result
        result["session_id"] = session_id
        path = self.transcripts_root() / cwd.replace("/", "-") / f"{session_id}.jsonl"
        try:
            title, usage = self._live.read(pid, path, _Summary)
        except OSError:
            return result
        if title:
            result["ai_title"] = title
        if usage:
            result["token_usage"] = usage
        return result
