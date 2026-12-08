"""Check that agentop's core can still drive the agent CLIs and tmux installed on this host. See spec/README.md."""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from itertools import permutations
from pathlib import Path

from agentop import harnesses
from agentop.harnesses import catalogue
from agentop.harnesses.base import Harness
from agentop.paths import HOME_ENV, data_dir
from cases import clear_instructions, handoff_clear, handoff_matrix, lifecycle, paxton_clear, signal_hook, relay
from tools import tmux
from tools.bench import Bench, Skip
from tools.isolation import redact
from tools.sandbox import Sandbox

# Relay's roles run on these, so the cases for what Relay rests on do too.
RELAY = ("claude", "codex")
ANY = tuple(h.name for h in harnesses.AGENTS)
# Each case's function, how many different harnesses it takes, and which ones.
CASES: dict[str, tuple[Callable, int, tuple[str, ...]]] = {
    "lifecycle": (lifecycle.run, 1, ANY),
    "signal-hook": (signal_hook.run, 1, ANY),
    "clear-instructions": (clear_instructions.run, 1, RELAY),
    "relay-loop": (relay.loop, 1, RELAY),
    "relay-parallel": (relay.parallel, 1, RELAY),
    "relay-push-back": (relay.push_back, 1, RELAY),
    "relay-confirm-owner": (relay.confirm_owner, 1, RELAY),
    "relay-confirm-timeout": (relay.confirm_timeout, 1, RELAY),
    "relay-switch": (relay.switch, 1, RELAY),
    "paxton-clear": (paxton_clear.run, 1, RELAY),
    "handoff-one-way": (handoff_matrix.one_way, 2, RELAY),
    "handoff-reply": (handoff_matrix.reply, 2, RELAY),
    "handoff-clear": (handoff_clear.run, 2, RELAY),
}

KEPT_RUNS = 5


def new_run(work_dir: Path) -> Path:
    """Make this run's folder, named by the time, and delete the oldest ones so that KEPT_RUNS are left with it."""
    # Only names made here: --work-dir may be a folder with other things in it.
    runs = sorted(p for p in work_dir.glob("run-*") if re.fullmatch(r"run-\d{8}-\d{6}", p.name))
    for old in runs[:-(KEPT_RUNS - 1)]:
        shutil.rmtree(old, ignore_errors=True)
    run = work_dir / time.strftime("run-%Y%m%d-%H%M%S")
    run.mkdir(mode=0o700)
    return run


def combinations(installed: list[Harness], only: list[str]) -> list[tuple[str, Callable, tuple[Harness, ...]]]:
    """(name, function, harnesses) for each case over the installed harnesses; `only` keeps a case, or a case:harness[:harness]."""
    found = [(":".join([case, *(h.name for h in chosen)]), function, chosen)
             for case, (function, count, names) in CASES.items()
             for chosen in permutations([h for h in installed if h.name in names], count)]
    return [c for c in found if not only or any(c[0] == name or c[0].startswith(f"{name}:") for name in only)]


def move_agentop(run: Path) -> None:
    """Point this process, and all it starts, at the run's own agentop folder, tmux server and temporary files."""
    for name in ("TMUX", "TMUX_PANE"):
        os.environ.pop(name, None)
    if python_path := os.environ.get("PYTHONPATH"):
        # The agents run in other folders, where PYTHONPATH=src would find nothing.
        os.environ["PYTHONPATH"] = os.pathsep.join(os.path.abspath(part) for part in python_path.split(os.pathsep))
    os.environ.update({HOME_ENV: str(run / ".agentop"), "AGENTOP_TMUX_SOCKET": tmux.SOCKET,
                       "TMUX_TMPDIR": str(run), "TMPDIR": str(run), "TEMP": str(run), "TMP": str(run)})


def find_installed(run: Path, sandbox: Sandbox) -> list[Harness]:
    """The harnesses the core finds on this host now. It asks each CLI for its models, so that runs isolated too."""
    with Bench(run / "discovery", sandbox) as bench:
        for harness in harnesses.AGENTS:
            try:
                bench.isolation.prepare(harness.name)
            except AssertionError:
                pass  # Not installed, or not signed in: its own cases say so.
        bench.isolate()
        subprocess.run(sandbox.command(sys.executable, "-c", "from agentop.harnesses import catalogue; catalogue.refresh()"),
                       check=True, timeout=120)
        return harnesses.installed()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("only", nargs="*", metavar="CASE", help=f"{', '.join(CASES)}; or one combination, such as "
                        "lifecycle:codex or handoff-reply:codex:claude (default: all)")
    parser.add_argument("--work-dir", type=Path, metavar="PATH", help="Where each run's folder goes (default: .spec in the agentop folder)")
    args = parser.parse_args(argv)
    if unknown := [name for name in args.only if name.split(":")[0] not in CASES]:
        parser.error(f"no such case: {', '.join(unknown)}")

    work_dir = (args.work_dir or data_dir() / ".spec").expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    run = new_run(work_dir)
    move_agentop(run)
    # A plain kill would skip the cleanup that removes the copied sign-ins.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    sandbox = Sandbox(run, run / "sandbox")
    try:
        sandbox.prepare()
        if sandbox.available:
            sandbox.verify()
        else:
            print("No bwrap: the agent CLIs can write outside the run's folder, such as to update themselves.")
        installed = find_installed(run, sandbox)
        print(f"{tmux.version()}; " + "; ".join(f"{h.name} {catalogue.entry(h.name).get('version')}" for h in installed))
        chosen = combinations(installed, args.only)
        if not chosen:
            print("Nothing to run: the installed harnesses make no such combination.", file=sys.stderr)
            return 1
        results = [run_case(run, sandbox, *case) for case in chosen]
    finally:
        sandbox.copy.unlink(missing_ok=True)
    print(", ".join(f"{results.count(r)} {r}" for r in ("passed", "failed", "skipped")) + f"; files in {run}")
    return 1 if "failed" in results or "passed" not in results else 0


def run_case(run: Path, sandbox: Sandbox, name: str, function: Callable, chosen: tuple[Harness, ...]) -> str:
    print(name, flush=True)
    began = time.monotonic()
    try:
        with Bench(run / name.replace(":", "-"), sandbox) as bench:
            bench.isolate(*chosen)
            bench.start_tmux()
            function(bench, *chosen)
        result, why = "passed", ""
    except Skip as exc:
        result, why = "skipped", f": {exc}"
    except Exception as exc:  # noqa: BLE001 - one case's failure must not stop the others
        result, why = "failed", redact(f": {type(exc).__name__}: {exc}")
    print(f"  {result} in {time.monotonic() - began:.0f}s{why}", flush=True)
    return result


if __name__ == "__main__":
    sys.exit(main())
