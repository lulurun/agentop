#!/usr/bin/env python3
"""The checks CI runs, run the same way here: python scripts/check.py [suite ...]. See docs/1_setup.md#checks."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
DESKTOP = ROOT / "desktop"
CRATE = DESKTOP / "src-tauri"
WORKERS = min(8, os.cpu_count() or 1)

# Sign-in, updates and the app, two Relay and history files: the quick set for a change.
# Every spec is in one of the two, so that a new one is placed by a decision.
SMOKE = ["app", "remote", "input", "views", "history", "palette", "relay", "relay-overview", "relay-decisions", "relay-activity", "leftovers"]
FULL_ONLY = [
    "area-toggles", "components", "control", "diagnostics", "header", "hidden-output", "layouts", "login", "pool", "recovery", "relay-health", "resize",
    "select", "tabclose", "tabs", "theme", "theme-canvas", "theme-panels", "theme-runtime", "theme-settings",
]
# What runs on macOS as well as Linux.
NATIVE = [
    "tests/unit/agentop/test_plugin_packaging.py",
    "tests/integration/agentop/service/v3/test_service_live.py",
    "tests/unit/agentop/skills/test_install.py",
    "tests/integration/agentop/harnesses/test_catalogue_discovery.py",
    "tests/integration/agentop/harnesses/test_prepare.py",
]


class Failed(Exception):
    pass


def environment(**extra: str) -> dict[str, str]:
    """This process's environment without what would point a test at a running agentop or tmux."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENTOP_", "TMUX"))}
    env["PYTHONPATH"] = str(ROOT / "src")
    return {**env, **extra}


class Run:
    """One suite: its commands, their output in one log."""

    def __init__(self, name: str, work: Path, args):
        self.name, self.work, self.args = name, work, args
        self.log = work / f"{name}.log"

    def say(self, text: str) -> None:
        with self.log.open("a") as out:
            out.write(text + "\n")

    def __call__(self, *command: object, cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
        words = [str(w) for w in command]
        self.say(f"$ {' '.join(words)}")
        with self.log.open("a") as out:
            code = subprocess.run(words, cwd=cwd, env=env or environment(), stdin=subprocess.DEVNULL,
                                  stdout=out, stderr=subprocess.STDOUT).returncode
        if code:
            raise Failed(f"{words[0]} exited with {code}")

    def need(self, *tools: str, folders: tuple[Path, ...] = ()) -> None:
        """A missing tool fails the suite: tests would otherwise skip, or run fewer cases, without saying."""
        missing = [t for t in tools if not shutil.which(t)]
        missing += [f"{f.relative_to(ROOT)} (run `npm ci` in {f.parent.relative_to(ROOT)})" for f in folders if not f.is_dir()]
        if missing:
            raise Failed("missing: " + ", ".join(missing))

    def need_tmux(self) -> None:
        """Guarded prompts read #{bracket_paste_flag}, which tmux has from 3.7."""
        self.need("tmux")
        said = subprocess.run(["tmux", "-V"], capture_output=True, text=True).stdout.strip()
        found = re.search(r"(\d+)\.(\d+)", said)
        if not found or (int(found[1]), int(found[2])) < (3, 7):
            raise Failed(f"needs tmux 3.7 or later, found {said or 'none'}")

    def own_agentop(self) -> None:
        """Fail unless Python finds this checkout's agentop, not an installed copy."""
        found = subprocess.run([sys.executable, "-c", "import agentop; print(agentop.__file__)"], cwd=self.work,
                               env=environment(), capture_output=True, text=True)
        self.say(f"agentop: {found.stdout.strip() or found.stderr.strip()}")
        if found.returncode or not Path(found.stdout.strip()).is_relative_to(ROOT / "src"):
            raise Failed("Python does not import agentop from this checkout")


_web_lock = threading.Lock()


def web(run: Run) -> Path:
    """The app, type checked and built once however many suites want it."""
    built = run.work / "web"
    with _web_lock:
        if not (built / "index.html").is_file():
            run.need("node", "npm", folders=(UI / "node_modules",))
            run("npm", "run", "build", "--", "--outDir", built, "--emptyOutDir", cwd=UI)
    return built


def python(run: Run, tests: tuple[str, ...] = ()) -> None:
    run.need_tmux()
    run.need("git", "sh", "bash", "zsh", "fish")
    run.own_agentop()
    # -rs lists every skipped test with its reason.
    run(sys.executable, "-m", "pytest", "-q", "-rs", "-n", run.args.pytest_workers, "-p", "no:cacheprovider", *tests)


def native(run: Run) -> None:
    run.need_tmux()
    run.need("git")
    run.own_agentop()
    run(sys.executable, "-m", "pytest", "-q", "-rs", "-n", min(2, run.args.pytest_workers), "-p", "no:cacheprovider", *NATIVE)


def ui(run: Run) -> None:
    # The build type checks first (`tsc --noEmit`).
    web(run)
    run("npm", "test", cwd=UI)


def api(run: Run) -> None:
    """The committed API schema and the types made from it are what the service generates."""
    run.need("node", "npx", folders=(UI / "node_modules",))
    run.own_agentop()
    schema, types = run.work / "openapi.json", run.work / "schema.d.ts"
    with schema.open("w") as out:
        if subprocess.run([sys.executable, "-m", "agentop.service.v3.openapi_export"], cwd=ROOT, env=environment(), stdout=out).returncode:
            raise Failed("the schema export failed")
    run("npx", "--no-install", "openapi-typescript", schema, "-o", types, cwd=UI)
    stale = [kept.relative_to(ROOT) for made, kept in ((schema, UI / "openapi.json"), (types, UI / "src/api/schema.d.ts"))
             if made.read_bytes() != kept.read_bytes()]
    if stale:
        raise Failed(f"out of date: {', '.join(map(str, stale))}. Run `npm run gen:api` in ui/")


_cargo_lock = threading.Lock()


def cargo_ready(run: Run) -> None:
    run.need("cargo", "node", "npm", folders=(DESKTOP / "node_modules",))
    # The crate embeds the icons, which are generated and not committed.
    run("npm", "run", "icons", cwd=DESKTOP)


def rust(run: Run) -> None:
    with _cargo_lock:
        cargo_ready(run)
        run("cargo", "test", "--locked", cwd=CRATE)


def rust_service(run: Run) -> None:
    """The ignored test which starts and stops a real service, with a home, data and tmux folder of its own."""
    with _cargo_lock:
        cargo_ready(run)
        run.need("tmux")
        run.own_agentop()
        run("cargo", "test", "--locked", "--no-run", cwd=CRATE)
        # Short: tmux's socket path has a length limit.
        with tempfile.TemporaryDirectory(prefix="agentop-rs-") as home:
            own = Path(home)
            agentop = own / "agentop"
            # serve won't start without an agent tool; the app starts it through a login shell, which sets its own PATH.
            agentop.write_text(f'#!/bin/sh\nPATH="{own}:$PATH" exec "{sys.executable}" -m agentop.cli "$@"\n')
            (own / "claude").write_text("#!/bin/sh\n")
            for tool in (agentop, own / "claude"):
                tool.chmod(0o755)
            toolchain = {name: os.environ.get(name, str(Path.home() / folder))
                         for name, folder in (("CARGO_HOME", ".cargo"), ("RUSTUP_HOME", ".rustup"))}
            env = environment(HOME=home, AGENTOP_HOME=str(own / "data"), TMUX_TMPDIR=home, AGENTOP_BIN=str(agentop),
                              SHELL="/bin/sh", **toolchain)
            try:
                run("cargo", "test", "--locked", "--", "--ignored", "--exact", "service::tests::starts_and_stops_a_real_service",
                    cwd=CRATE, env=env)
            finally:
                subprocess.run(["tmux", "kill-server"], env=env, capture_output=True)
            if "1 passed" not in run.log.read_text():
                raise Failed("the real service test did not run")


def browser(run: Run, specs: list[str]) -> None:
    unplaced = {p.name.removesuffix(".spec.ts") for p in (UI / "e2e").glob("*.spec.ts")} ^ {*SMOKE, *FULL_ONLY}
    if unplaced:
        raise Failed(f"add to SMOKE or FULL_ONLY in scripts/check.py, or take out: {', '.join(sorted(unplaced))}")
    run.need_tmux()
    run.need("node", "npx", "git", folders=(UI / "node_modules",))
    run.own_agentop()
    built = web(run)
    report = UI / "playwright-report" / run.name
    env = environment(AGENTOP_E2E_PYTHON=sys.executable, AGENTOP_E2E_WEB_DIR=str(built),
                      PLAYWRIGHT_HTML_OUTPUT_DIR=str(report), PLAYWRIGHT_HTML_OPEN="never")
    # No retries: a test which fails once has failed.
    run("npx", "--no-install", "playwright", "test", *[f"{s}.spec.ts" for s in specs], "--fully-parallel",
        "--workers", run.args.browser_workers, "--forbid-only", "--retries", "0", "--trace", "retain-on-failure",
        "--reporter", "list,html", "--output", UI / "test-results" / run.name, cwd=UI, env=env)


SUITES = {
    "python": python,
    "ui": ui,
    "api": api,
    "rust": rust,
    "rust-service": rust_service,
    "browser-smoke": lambda run: browser(run, SMOKE),
    "browser-full": lambda run: browser(run, []),
    "native": native,
}
# Everything a pull request is checked with on Linux; `native` is part of `python`.
DEFAULT = ["python", "ui", "api", "rust", "rust-service", "browser-smoke"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suites", nargs="*", metavar="suite", help=f"{', '.join(SUITES)}; default: {' '.join(DEFAULT)}")
    parser.add_argument("--pytest-workers", type=int, default=WORKERS)
    parser.add_argument("--browser-workers", type=int, default=WORKERS)
    parser.add_argument("--serial", action="store_true", help="one suite at a time")
    args = parser.parse_args()
    names = list(dict.fromkeys(args.suites)) or DEFAULT
    if unknown := [n for n in names if n not in SUITES]:
        parser.error(f"no suite {', '.join(unknown)}; there are {', '.join(SUITES)}")
    work = Path(tempfile.mkdtemp(prefix="agentop-check-"))
    printing = threading.Lock()

    def check(name: str) -> tuple[str, str, float]:
        run, started, problem = Run(name, work, args), time.monotonic(), ""
        try:
            SUITES[name](run)
        except (Failed, OSError) as exc:
            problem = str(exc)
            run.say(problem)
        took = time.monotonic() - started
        with printing:
            print(f"\n===== {name} =====\n{run.log.read_text(errors='replace') if run.log.exists() else ''}", flush=True)
        return name, problem, took

    with ThreadPoolExecutor(1 if args.serial else len(names)) as pool:
        results = list(pool.map(check, names))
    print("\n===== summary =====")
    for name, problem, took in results:
        print(f"{'FAIL' if problem else 'ok':4}  {name:14} {took:5.0f}s  {problem}")
    failed = any(problem for _, problem, _ in results)
    if failed:
        print(f"Logs: {work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
