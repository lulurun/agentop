from __future__ import annotations

import json
import re
import shlex
import shutil
from typing import Optional


from agentop import oneshot
from agentop.agentclis.base import AgentCli, CliRunner, Model, ModelList, infer_tier
from agentop.results import SavedSession, saved_session
from agentop.core.drivers.antigravity import _TRANSCRIPT, _USER_INPUT_RE, AntigravityDriver


class AntigravityAgentCli(AntigravityDriver, AgentCli):

    builtin_models = (
        Model("Gemini 3.8 Flash (Low)", "gemini-3.8-flash-low", "light"),
        Model("Gemini 3.8 Flash (High)", "gemini-3.8-flash-high", "standard"),
        Model("Claude Opus 4.6 (Thinking)", "claude-opus-4-6-thinking", "complex"),
    )

    def list_models(self, run: CliRunner) -> ModelList:
        """`agy models`: one "<id>\\t<label>" line per model the account can use."""
        models = []
        # Without the moved folder it would write the real one and start agy's updater there.
        for line in run([*shlex.split(self._dir_flag()), "models"], None).splitlines():
            model_id, tab, label = line.strip().partition("\t")
            if tab and re.fullmatch(r"[A-Za-z0-9._:/-]+", model_id):
                label = label.strip() or model_id
                models.append(Model(label, model_id, infer_tier(label)))
        if not models:
            raise RuntimeError("agy models listed no models")
        return ModelList(tuple(models), source="agy models")

    ask_model = "gemini-3.8-flash-low"

    def ask_cmd(self, system: str, model: Optional[str] = None) -> list[str]:
        # agy has no system prompt flag, and print mode takes the prompt only as -p's
        # own value (`-p=…`), never from stdin: ask() puts both there.
        return ["agy", "--model", model or self.ask_model, "--output-format", "json", "--disable-slash-commands"]

    def ask(self, prompt, system, cwd, timeout=180, stop=lambda: False, model=None) -> str:
        cmd = self.ask_cmd(system, model)
        cmd[0] = self.executable or shutil.which(cmd[0]) or cmd[0]
        if flag := self._dir_flag():
            cmd.extend(shlex.split(flag))
        cmd.append(f"-p={system}\n\n{prompt}")
        return self.ask_answer(oneshot.run(self.name, cmd, "", cwd, timeout, stop))

    def ask_answer(self, stdout: str) -> str:
        lines = [line for line in stdout.splitlines() if line.strip()]
        try:
            result = json.loads(lines[-1])
        except (IndexError, ValueError):
            raise RuntimeError(f"agy printed no result: {stdout.strip()[:200]!r}") from None
        # Print mode keeps its conversation like any other; an answer isn't a session to list or archive.
        conversation = str(result.get("conversation_id") or "")
        if re.fullmatch(r"[0-9a-f-]{36}", conversation):
            shutil.rmtree(self.transcripts_root() / conversation, ignore_errors=True)
        if result.get("status") != "SUCCESS":
            raise RuntimeError(f"agy: {str(result.get('status') or result)[:200]}")
        return str(result.get("response") or "").strip()

    def get_saved_sessions(self, limit: int = 20) -> list[SavedSession]:
        """Return saved antigravity sessions from the brain transcript directory."""
        brain_dir = self.transcripts_root()
        if not brain_dir.exists():
            return []
        cwd_map = self._conv_to_cwd_map()
        sessions = []
        for conv_dir in brain_dir.iterdir():
            if not conv_dir.is_dir():
                continue
            session_id = conv_dir.name
            transcript = conv_dir / _TRANSCRIPT
            if not transcript.exists():
                continue
            title = None
            try:
                with open(transcript) as f:
                    for line in f:
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("type") == "USER_INPUT" and not title:
                            raw = obj.get("content", "")
                            text = re.sub(r"<[^>]+>", "", raw).strip()
                            title = text[:80] + ("…" if len(text) > 80 else "")
                            break
            except OSError:
                continue
            sessions.append(saved_session(self.name, session_id, title, cwd_map.get(session_id), transcript.stat().st_mtime))
        sessions.sort(key=lambda x: x["last_active"], reverse=True)
        return sessions[:limit]

    def get_session_meta(self, pid: int, cwd: str) -> dict:
        """The first user message in the session log, as the title."""
        log_file = self._find_log_file(pid)
        if not log_file:
            return {}
        try:
            with open(log_file) as f:
                for line in f:
                    m = _USER_INPUT_RE.search(line)
                    if m:
                        text = m.group(1)
                        return {"ai_title": text[:80] + ("…" if len(text) > 80 else "")}
        except OSError:
            pass
        return {}
