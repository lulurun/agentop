"""Relay's modules import each other in no new cycle. The baseline is what is left to remove, and only shrinks."""

from pathlib import Path

import agentop
from tests.support.boundaries import (
    RELAY,
    check_cycles,
    check_reads_nothing,
    check_unresolved,
    graph,
)
from tests.support.imports import scan

SRC = Path(agentop.__file__).parent
# Every import inside a cycle, by module below agentop.plugins.relay: one component of 14 modules.
CYCLIC_BASELINE = {
    "archive": {"relay"},
    "budget": {"relay"},
    "engine": {"budget", "metrics", "providers", "recommend", "relay", "telemetry", "worktrees"},
    "gitops": {"relay"},
    "journal": {"archive", "engine", "relay", "storage"},
    "metrics": {"budget"},
    "providers": {"engine", "relay"},
    "recommend": {"budget", "engine", "providers", "relay"},
    "relay": {"engine", "journal", "providers", "reuse", "telemetry", "upgrade"},
    "reuse": {"journal"},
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


def test_recovery_is_decided_without_the_machine_or_the_saved_state():
    check_reads_nothing(scan(SRC), f"{RELAY}.recovery_policy", {
        f"{RELAY}.recovery_policy": {"__future__", "dataclasses", f"{RELAY}.wording"},
        f"{RELAY}.wording": {"__future__", "time"},
    })


def test_health_and_engine_know_nothing_of_recovery_or_of_status():
    edges = graph(scan(SRC), RELAY)
    above = {"recovery", "recovery_policy", "proving", "notices", "status"}
    assert not edges["health"] & {*above, "engine", "relay", "delivery"}
    assert not edges["engine"] & above
    assert not edges["status"] & {"recovery", "proving", "notices", "engine", "relay"}
