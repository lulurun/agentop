"""Reading a tool's screen by its structure: where its input line, dialog and last entry stand.

Agents print and quote prompts and limit messages, so words count only in the place the tool itself puts them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence

from agentop.core import ScreenReading
from agentop.core.status.health import wording

_ESCAPES = re.compile(r"\x1b(?:\[[0-9;:?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][0-9A-Za-z]|[=>])")
RULE = re.compile(r"\s*[─━▔]{8,}\s*")
# The key help that ends a dialog: "Enter to confirm · Esc to cancel", "enter continue · esc back", "↑/↓ Navigate".
_KEYS = re.compile(r"(?:press )?(?:enter|esc|tab|shift\+\S+|ctrl\+\w|↑/↓|keyboard:)(?=[ :])", re.IGNORECASE)
# A command or file preview inside a dialog stands between these.
_FENCE = re.compile(r"\s*╌{8,}\s*")
_CHOSEN = re.compile(r"\s*[❯›>] \S")


def lines_of(screen: str) -> list[str]:
    """The screen's lines that hold something, without colours."""
    return [line.rstrip() for line in _ESCAPES.sub("", screen).splitlines() if line.strip()]


def is_rule(line: str) -> bool:
    return RULE.fullmatch(line) is not None


def joined(lines: Iterable[str]) -> str:
    return " ".join(" ".join(lines).split())


def key_help(lines: Sequence[str], width: int) -> int | None:
    """Where the key help that closes the screen starts; None if anything but its own wrapped lines follows it."""
    for at in range(len(lines) - 1, max(-1, len(lines) - 4), -1):
        if _KEYS.match(lines[at].strip()):
            for line, following in zip(lines[at:], lines[at + 1:]):
                # Only a line that had no room for the next word goes on below, or one cut at a separator.
                if not line.endswith("·") and len(line) + 1 + len(following.split()[0]) <= width - 1:
                    return None
            return at
    return None


def width_of(lines: Sequence[str]) -> int:
    return max((len(line) for line in lines), default=0)


def last_entry(lines: Sequence[str], starts: Callable[[str], bool], skip: Callable[[str], bool]) -> list[str]:
    """The conversation's last entry: from the last line that starts one to the end, leaving out the tool's own notes."""
    kept = [line for line in lines if not skip(line)]
    for at in range(len(kept) - 1, -1, -1):
        if starts(kept[at]):
            return kept[at:]
    return []


def dialog(kinds: Sequence[tuple[str, re.Pattern[str]]], shown: Sequence[str]) -> ScreenReading:
    """The reading of an open dialog, from its own lines: the first kind whose pattern matches, else `other`."""
    text = joined(shown)
    kind = next((kind for kind, pattern in kinds if pattern.search(text)), "other")
    return ScreenReading(dialog=kind, wording=wording(joined(_question(shown))))


def _question(shown: Sequence[str]) -> list[str]:
    """The lines above its choices in which a dialog asks, without the command or file it previews or a sign-in link."""
    chosen = next((at for at, line in enumerate(shown) if _CHOSEN.match(line)), len(shown))
    asked, fenced = [], False
    for line in shown[:chosen]:
        if _FENCE.fullmatch(line):
            fenced = not fenced
        elif not fenced and re.search(r"\w", line) and "://" not in line:
            asked.append(line)
            if "?" in line:
                break
    return asked[-3:]
