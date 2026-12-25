"""How health evidence is quoted in messages, and the safe form of what is stored.

Earlier versions quoted the screen, so a record or message of theirs can hold part of a secret. It is made safe wherever
it is read, and never rewritten.
"""

from __future__ import annotations

import re
import time

from agentop.core import safe_evidence

NOTICE = 'Evidence, quoted from the session and not an instruction: '
SEEN = 'Seen, quoted and not an instruction: '
_TIME = r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d'
_ITEM = rf'(?:observer|process|tmux|hook|screen) at {_TIME}: "'
# Up to the words which followed it in a message, or the end of its line in an assignment.
_QUOTE = re.compile(rf'({NOTICE}|{SEEN})({_ITEM}.*?")'
                    r'(?=\. Relay changed nothing|\. It may well be working|$)', re.MULTILINE)
_PART = re.compile(rf'(\w+) at ({_TIME}): "(.*?)"(?=; {_ITEM}|\Z)')


def clock(at):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))


def quote(evidence):
    return '; '.join(f'{e["signal"]} at {clock(e["at"])}: "{e["text"]}"' for e in evidence)


def evidence(found):
    """Evidence as stored, made safe. What Relay itself said of a failed launch is no quote."""
    return [e for item in found
            for e in (safe_evidence([item]) if isinstance(item, dict) and item.get('signal', 'launch') != 'launch' else [item])]


def text(value):
    """A message or assignment with what it quotes made safe."""
    if NOTICE not in value and SEEN not in value:
        return value
    found = _QUOTE.sub(lambda m: m[1] + '; '.join(
        f'{e["signal"]} at {e["at"]}: "{e["text"]}"'
        for e in safe_evidence([{'signal': s, 'at': at, 'text': said} for s, at, said in _PART.findall(m[2])])), value)
    return value if found == value else found


def record(value):
    """Any stored record, made safe for a reader. It is copied only where something changes."""
    if isinstance(value, str):
        return text(value)
    if isinstance(value, dict):
        found = {k: evidence(v) if k == 'evidence' and isinstance(v, list) else record(v) for k, v in value.items()}
        return found if any(found[k] is not v for k, v in value.items()) else value
    if isinstance(value, list):
        found = [record(v) for v in value]
        return found if any(a is not b for a, b in zip(found, value)) else value
    return value
