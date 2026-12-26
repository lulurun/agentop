"""How text and times from the records are written for people."""

from __future__ import annotations

import time

TEXT = 400


def clip(value, size=TEXT):
    text = ' '.join(value.split()) if isinstance(value, str) else ''
    return text if len(text) <= size else text[:size - 1] + '…'


def clock(at):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))
