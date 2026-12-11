"""Child processes of the tests import this checkout's agentop, not an installed one."""

import os

import pytest

from tests.support import REPO_ROOT

SRC = str(REPO_ROOT / "src")


def checkout_pythonpath(current: str | None) -> str:
    """`current` with this checkout's src first, and its other entries kept."""
    others = current.split(os.pathsep) if current else []
    return os.pathsep.join([SRC, *(p for p in others if not p or os.path.realpath(p) != os.path.realpath(SRC))])


def use_checkout_src(config: pytest.Config) -> None:
    """Set PYTHONPATH for this pytest run's children; undone when the run ends."""
    patch = pytest.MonkeyPatch()
    patch.setenv("PYTHONPATH", checkout_pythonpath(os.environ.get("PYTHONPATH")))
    config.add_cleanup(patch.undo)
