"""The harnesses' plain data: model tiers, a tool's models, its quota windows, and its saved sessions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, TypedDict

TIERS = ("light", "standard", "complex")


@dataclass(frozen=True)
class Model:
    label: str
    id: str
    tier: str
    # Other names the tool takes for it, such as Claude's "opus".
    aliases: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class ModelList:
    """What a tool said it supports, and how it was asked."""

    models: tuple[Model, ...]
    source: str
    default: Optional[str] = None


@dataclass(frozen=True)
class QuotaWindow:
    name: str
    used_percent: float
    resets_at: Optional[float] = None
    # The models this limit is scoped to, as the provider names them; empty: every model.
    models: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuotaReading:
    """What a tool's quota surface said, when and for which account; `reason` says why there are no windows."""

    windows: tuple[QuotaWindow, ...] = ()
    observed_at: Optional[float] = None
    source: Optional[str] = None
    # A hash of the provider's account id, never the id.
    account: Optional[str] = None
    # Read just now with the stored sign-in, so it is that sign-in's even without an account id.
    current_signin: bool = False
    # The provider says ordinary use is refused now.
    blocked: bool = False
    reason: Optional[str] = None


class SavedSession(TypedDict, total=False):
    session_id: str
    title: str | None
    cwd: str
    tool: str
    last_active: float
    resume_cmd: str  # added by ops.get_saved_sessions


def saved_session(tool: str, session_id: str, title: str | None, cwd: str | None, last_active: float) -> SavedSession:
    return {"session_id": session_id, "title": title, "cwd": cwd or "", "tool": tool, "last_active": last_active}
