from __future__ import annotations

import json
import sqlite3
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Optional


from agentop.agentclis import usage
from agentop.agentclis.base import (
    AgentCli,
    CliRunner,
    Model,
    ModelList,
    QuotaWindow,
    files_under,
    infer_tier,
    tail_records,
)
from agentop.core.conversation import epoch, json_lines
from agentop.results import SavedSession, saved_session
from agentop.core.drivers.codex import CodexDriver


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


class CodexAgentCli(CodexDriver, AgentCli):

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
            token_usage = self.token_usage(path) if path.is_file() else None
            if token_usage:
                meta["token_usage"] = token_usage
        return meta
