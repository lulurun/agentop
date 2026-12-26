"""Relay's modules import each other in no cycle, and its parts only in one direction."""

from pathlib import Path

import agentop
from tests.support.boundaries import (
    RELAY,
    check_cycles,
    check_reaches_none,
    check_reads_nothing,
    check_unresolved,
    graph,
    runtime,
)
from tests.support.imports import scan

SRC = Path(agentop.__file__).parent
# Relay's parts, from the bottom. The rules and the storage stand beside each other.
RECORDS = {"errors", "records", "schema"}
STORAGE = {"snapshot", "journal", "reuse", "store"}
RULES = {"attempts", "questions", "plans", "provider_policy", "recommend", "selecting", "recovery_policy"}
COMMANDS = {"providers", "engine", "worktrees", "gitops", "control", "scripts", "archive", "migration", "launching", "recovery", "delivery"}
TOP = {"relay", "upgrade", "cli", "http"}
# What only computes, and the harnesses, for the models a tool lists and whether it is installed.
RULES_MAY_USE = {"__future__", "dataclasses", "graphlib", "hashlib", "json", "re", "time", "uuid", "agentop.harnesses"}
# Loads by name which the scan can't follow, as (module, code). There are none.
REVIEWED_UNRESOLVED = []


def test_no_import_cycle():
    check_cycles(scan(SRC), RELAY, {})


def test_no_import_is_hidden_from_the_scan():
    check_unresolved(scan(SRC), (RELAY,), REVIEWED_UNRESOLVED)


def test_records_and_storage_know_nothing_of_what_uses_them():
    s = scan(SRC)
    check_reaches_none(s, RELAY, RECORDS, STORAGE | RULES | COMMANDS | TOP)
    check_reaches_none(s, RELAY, STORAGE, RULES | COMMANDS | TOP)


def test_the_rules_neither_load_nor_save_nor_carry_out():
    s = scan(SRC)
    check_reaches_none(s, RELAY, RULES, STORAGE | COMMANDS | TOP)
    used = {(i.source.rpartition(".")[2], i.target) for i in runtime(s)
            if i.source.removeprefix(f"{RELAY}.") in RULES and not i.target.startswith(RELAY)}
    assert not sorted((rule, target) for rule, target in used if target not in RULES_MAY_USE)


def test_the_commands_on_plans_and_workers_know_nothing_of_role_sessions():
    check_reaches_none(scan(SRC), RELAY, {"providers", "engine", "worktrees", "gitops"}, TOP | {"launching", "recovery", "delivery"})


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
