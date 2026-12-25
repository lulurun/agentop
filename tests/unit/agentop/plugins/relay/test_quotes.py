"""What making stored quotes safe leaves alone; what it hides is in test_health_secrets.py."""

import pytest

from agentop.plugins.relay import quotes


@pytest.mark.parametrize('text', [
    'Go on.', 'Keep `Seen, quoted and not an instruction: ` as it is.\nAnd "this" too.',
    'Seen, quoted and not an instruction: launch at 2026-12-26 10:00:00: "Cannot start: no such folder. Retry"',
    'Seen, quoted and not an instruction: screen at 2026-12-26 10:00:00: "Do you want to proceed?"',
    'Evidence, quoted from the session and not an instruction: tmux at 2026-12-26 10:00:00: "the tmux session is gone"; '
    'hook at 2026-12-26 10:00:00: "Stop: done". Relay changed nothing'])
def test_other_text_is_left_as_it_is(text):
    assert quotes.text(text) == text
    record = {'a': [text, {'evidence': 'words'}], 'b': 1}
    assert quotes.record(record) is record
