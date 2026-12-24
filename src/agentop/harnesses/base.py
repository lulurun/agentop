"""Harness: the core's harness interface (core/harness.py) plus what the rest of agentop asks of a tool:
models, one-shot prompts, saved sessions, usage. Each tool's module subclasses it."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable, Iterator
from functools import cached_property
from pathlib import Path
from typing import Optional

from agentop.core import harness as core
from agentop.harnesses import catalogue, oneshot, transcript_index
from agentop.harnesses.live_log import LiveLogs
from agentop.harnesses.models import (  # noqa: F401
    TIERS,
    Model,
    ModelList,
    QuotaWindow,
    SavedSession,
)

# Run the tool's program with these arguments and stdin; returns stdout, raises RuntimeError.
CliRunner = Callable[[list[str], Optional[str]], str]

_EFFORT = re.compile(r"\((minimal|low|medium|high|xhigh|max|thinking)\)", re.IGNORECASE)
_LIGHT = re.compile(r"\b(fastest|quick|affordable|easier|cheap|cheapest|lightweight|lite|mini|nano)\b|\bfast\b.*\bsimpler\b", re.IGNORECASE)
_COMPLEX = re.compile(r"\b(complex|hardest|toughest|most capable|longest-running|deep reasoning|thinking)\b", re.IGNORECASE)


def infer_tier(label: str, description: str = "") -> str:
    """A tier from the tool's own words for a model: its effort suffix, else its description."""
    effort = _EFFORT.search(label)
    if effort:
        word = effort.group(1).lower()
        return "light" if word in ("minimal", "low") else "complex" if word in ("xhigh", "max", "thinking") else "standard"
    text = f"{label} {description}"
    if _COMPLEX.search(text):
        return "complex"
    if _LIGHT.search(text):
        return "light"
    return "standard"


def normalize(name: str) -> str:
    """A model name as compared: lower case, punctuation as spaces ("GPT-6.2-Sol" is "gpt 6 2 sol")."""
    return " ".join(re.findall(r"[a-z0-9]+", name.lower()))


def files_under(base: Path) -> Iterator[Path]:
    """Every file below base, not following links."""
    if base.is_dir():
        for path in base.rglob("*"):
            if path.is_file() and not path.is_symlink():
                yield path


def tail_records(path: Path, size: int = 512 * 1024) -> list[dict]:
    """The JSON records in the last `size` bytes of a JSON-lines file, oldest first."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            end = f.tell()
            f.seek(max(0, end - size))
            data = f.read().decode(errors="replace")
    except OSError:
        return []
    lines = data.splitlines()[1:] if end > size else data.splitlines()
    found = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            found.append(record)
    return found


class Harness(core.Harness):
    """A tool's whole harness: how it runs, and its models, one-shot prompts, saved sessions, usage and metadata."""

    def context_tokens(self, path: Path) -> tuple[int, int] | None:
        """(tokens in the context now, the model's window) from the end of a transcript, or None."""
        return None

    def transcript_index(
        self, folders: transcript_index.FolderCache, root: Path,
    ) -> transcript_index.CodexIndex | transcript_index.ClaudeIndex | None:
        """Finds many sessions' transcripts under `root` as `transcript_files` does one's, or None without a faster way."""
        return None

    def skills_dir(self) -> Optional[Path]:
        """Where the tool looks for the user's skills, or None when agentop installs none for it."""
        return None

    # Used only until the tool's own list is in the catalogue, or when it can't be asked.
    builtin_models: tuple[Model, ...] = ()
    _models: Optional[tuple[Model, ...]] = None

    @property
    def models(self) -> tuple[Model, ...]:
        """The models a session can be started with: the discovered catalogue's, else the builtin ones."""
        return self.listed_models() or self.builtin_models

    def listed_models(self) -> tuple[Model, ...]:
        """Only the models the tool itself listed (the catalogue): what Sessions and Relay offer."""
        if self._models is not None:
            return self._models
        return catalogue.models_for(self.name)

    @models.setter
    def models(self, value) -> None:
        self._models = tuple(value)

    def find_model(self, name: str, models: Optional[tuple[Model, ...]] = None) -> Optional[Model]:
        """The model named by its label, ID or an alias, ignoring case and punctuation; among `models`, default self.models."""
        wanted = normalize(name)
        if not wanted:
            return None
        for model in self.models if models is None else models:
            if wanted in (normalize(model.label), normalize(model.id), *(normalize(a) for a in model.aliases)):
                return model
        return None

    def model_id(self, name: str, models: Optional[tuple[Model, ...]] = None) -> str:
        """The tool's ID for a model named by its label, ID or an alias. Raises ValueError."""
        models = self.models if models is None else models
        model = self.find_model(name, models)
        if model is not None:
            return model.id
        offered = ", ".join(f'"{m.label}"' for m in models) or "none, only its default"
        raise ValueError(f"{self.name} can't start with model {name!r}. Models: {offered}")

    def list_models(self, run: CliRunner) -> Optional[ModelList]:
        """Ask the installed program which models it supports, sending no prompt; None when it has no way to say."""
        return None

    def configured_model(self) -> Optional[str]:
        """The model the tool's own config starts with, when it records one agentop can read."""
        return None

    def quota(self) -> Optional[list[QuotaWindow]]:
        """The tool's usage limits as its own records last saw them, or None when it keeps none."""
        return None

    # ------------------------------------------------------------------ one-shot prompts
    # For agentop's own use of a model, such as the Memory plugin's session
    # summaries: one prompt in, one answer out, with no tools, no tmux, and
    # nothing saved as a session of the tool's.

    # The model ask_cmd uses, for the record of what wrote an answer.
    ask_model: Optional[str] = None

    def ask_cmd(self, system: str, model: Optional[str] = None) -> Optional[list[str]]:
        """The command that answers one prompt on stdin with `model` (default ask_model), or None if the tool can't."""
        return None

    def ask(
        self,
        prompt: str,
        system: str,
        cwd: Path,
        timeout: float = 180,
        stop: Callable[[], bool] = lambda: False,
        model: Optional[str] = None,
    ) -> str:
        """Answer one prompt. Raises RuntimeError with the reason when it can't, or when stop() turns true."""
        cmd = self.ask_cmd(system, model) if model else self.ask_cmd(system)
        if cmd is None:
            raise RuntimeError(f"{self.name} can't answer a one-shot prompt")
        cmd[0] = self.executable or shutil.which(cmd[0]) or cmd[0]
        return self.ask_answer(oneshot.run(self.name, cmd, prompt, cwd, timeout, stop))

    def ask_answer(self, stdout: str) -> str:
        """The answer, from what ask_cmd printed."""
        return stdout.strip()

    # ------------------------------------------------------------------ saved sessions

    def get_saved_sessions(self, limit: int = 20) -> list[SavedSession]:
        """Return a list of saved/historical sessions that can be resumed."""
        return []

    def archive_files(self, root: Path) -> Iterator[Path]:
        """The files under the transcripts root that the Memory archive keeps a copy of."""
        return files_under(root)

    def memory_folder(self, session_id: str | None, cwd: str | None) -> Optional[Path]:
        """The folder of notes the tool keeps for the session's project, for a person to read, or None if it keeps none."""
        return None

    def request_usage(self, path: Path) -> list[dict] | None:
        """Timestamped, deduplicable request observations with nullable token fields."""
        return None

    def searchable(self, relative: Path) -> bool:
        """Whether a transcript's messages go in the Memory search table. `relative` is to the transcripts root."""
        return True

    # ------------------------------------------------------------------ metadata

    def get_session_meta(self, pid: int, cwd: str) -> dict:
        """What the live process is doing: any of session_id, ai_title, token_usage, and the tool's own extras."""
        return {}

    @cached_property
    def _live(self) -> LiveLogs:
        return LiveLogs()

    def forget_session_meta(self, live_pids: set[int]) -> None:
        """Drop what get_session_meta kept for processes not in `live_pids`."""
        self._live.keep(live_pids)

