from __future__ import annotations

import json
import re
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Optional


from agentop.agentclis import usage
from agentop.agentclis.base import AgentCli, CliRunner, Model, ModelList, files_under, infer_tier, tail_records
from agentop.core.conversation import epoch, json_lines
from agentop.results import SavedSession, saved_session
from agentop.core.drivers.claude import ClaudeDriver, _sum_usage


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


class ClaudeAgentCli(ClaudeDriver, AgentCli):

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
        """From ~/.claude/sessions/<pid>.json (session ID, remote control) and one read of the transcript (title, usage)."""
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
            records = list(json_lines(path))
        except OSError:
            return result
        titles = [r.get("aiTitle") for r in records if r.get("type") == "ai-title"]
        if titles and titles[-1]:
            result["ai_title"] = titles[-1]
        usage = _sum_usage(records)
        if usage:
            result["token_usage"] = usage
        return result
