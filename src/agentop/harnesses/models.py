"""The harnesses' plain data: model tiers, a tool's models, and its quota windows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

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
