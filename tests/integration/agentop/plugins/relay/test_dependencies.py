"""Relay's modules import each other in no new cycle. The baseline is what is left to remove, and only shrinks."""

from pathlib import Path

import agentop
from tests.support.boundaries import RELAY, check_cycles, check_unresolved
from tests.support.imports import scan

SRC = Path(agentop.__file__).parent
# Every import inside a cycle at 7177dac, by module below agentop.plugins.relay: one component of 19 modules.
CYCLIC_BASELINE = {
    "archive": {"relay"},
    "budget": {"relay"},
    "control": {"relay"},
    "delivery": {"budget", "control", "engine", "health", "providers", "recovery", "relay", "scripts", "telemetry", "worktrees"},
    "engine": {"budget", "delivery", "metrics", "providers", "recommend", "recovery", "relay", "telemetry", "worktrees"},
    "gitops": {"relay"},
    "health": {"engine", "recovery", "relay"},
    "journal": {"archive", "engine", "relay", "storage"},
    "metrics": {"budget"},
    "providers": {"engine", "relay"},
    "recommend": {"budget", "engine", "providers", "relay"},
    "recovery": {"budget", "control", "engine", "gitops", "health", "providers", "recommend", "relay", "worktrees"},
    "relay": {"engine", "health", "journal", "providers", "reuse", "telemetry", "upgrade"},
    "reuse": {"journal"},
    "scripts": {"engine", "relay"},
    "storage": {"budget", "engine", "relay"},
    "telemetry": {"budget"},
    "upgrade": {"engine", "providers", "relay"},
    "worktrees": {"gitops", "relay"},
}
# Loads by name which the scan can't follow, as (module, code). There are none.
REVIEWED_UNRESOLVED = []


def test_no_new_import_cycle():
    check_cycles(scan(SRC), RELAY, CYCLIC_BASELINE)


def test_no_import_is_hidden_from_the_scan():
    check_unresolved(scan(SRC), (RELAY,), REVIEWED_UNRESOLVED)
