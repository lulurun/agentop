"""Text from the records, cut to what the app shows."""

from __future__ import annotations

TEXT = 400


def clip(value, size=TEXT):
    text = ' '.join(value.split()) if isinstance(value, str) else ''
    return text if len(text) <= size else text[:size - 1] + '…'
