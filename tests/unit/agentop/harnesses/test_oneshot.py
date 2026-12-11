from __future__ import annotations

import pytest

from agentop.harnesses.base import Harness
from tests.support.fixtures import real_ask

__all__ = ["real_ask"]


def test_a_tool_without_one_shot_prompts_says_so(real_ask, tmp_path):
    with pytest.raises(RuntimeError, match="can't answer"):
        Harness().ask("x", "s", tmp_path)
