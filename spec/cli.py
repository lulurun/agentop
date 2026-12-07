"""Run the behavior specs against the agentop this Python imports. See spec/README.md."""

import argparse
import os
import subprocess
import sys
import tempfile
from importlib.util import find_spec
from pathlib import Path

from agentop.paths import DEFAULT_HOME, HOME_ENV, data_dir
from agentop.plugin import DIRS_ENV

SPECS = Path(__file__).resolve().parent
NO_TESTS_COLLECTED = 5  # pytest.ExitCode.NO_TESTS_COLLECTED


def main(argv: list[str] | None = None) -> int:
    plugins = sorted(p.name for p in (SPECS / "plugins").iterdir() if p.is_dir() and not p.name.startswith(("_", ".")))
    parser = argparse.ArgumentParser(description="Run agentop's behavior specs.")
    parser.add_argument("--target", choices=["core", *plugins], help="Run only core or one plugin's specs (default: all)")
    parser.add_argument("--work-dir", type=Path, metavar="PATH", help="Workspace (default: .spec inside the agentop data folder)")
    args = parser.parse_args(argv)

    if find_spec("pytest") is None:
        print("spec: pytest is required: python -m pip install pytest", file=sys.stderr)
        return 1

    if args.target is None:
        selection = [str(SPECS)]
    elif args.target == "core":
        selection = ["--ignore", str(SPECS / "plugins"), str(SPECS)]
    else:
        selection = [str(SPECS / "plugins" / args.target)]
    status = run_pytest(selection, args.work_dir)
    if status == NO_TESTS_COLLECTED:
        print(f"spec: no specs collected for target {args.target or 'all'!r} (exit 5).")
    return status


def run_pytest(selection: list[str], work_dir: Path | None) -> int:
    try:
        outer = data_dir().resolve()
        workspace = (work_dir.expanduser() if work_dir else outer / ".spec").resolve()
        state = workspace / ".agentop"
        agentop_roots = {outer, Path(DEFAULT_HOME).expanduser().resolve()}
        if workspace in agentop_roots or state in agentop_roots or state.is_symlink():
            raise ValueError("choose a workspace with a separate, non-symlinked .agentop folder")
        state.mkdir(parents=True, exist_ok=True)
        # Pytest clears its basetemp. Give it a fresh path reserved for this run.
        runtime = Path(tempfile.mkdtemp(prefix="run-", dir=workspace))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"spec: cannot prepare workspace: {exc}", file=sys.stderr)
        return 1

    env = os.environ.copy()
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "TMUX", "TMUX_PANE", DIRS_ENV):
        env.pop(name, None)
    # Pytest and the agents run in other folders, where PYTHONPATH=src would find nothing.
    if python_path := env.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.pathsep.join(os.path.abspath(part) for part in python_path.split(os.pathsep))
    env.update({
        HOME_ENV: str(state),
        # The caller's own data folder, which specs only read.
        "AGENTOP_SPEC_OUTER": str(outer),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "TMPDIR": str(runtime),
        "TEMP": str(runtime),
        "TMP": str(runtime),
        "XDG_CACHE_HOME": str(runtime / "cache"),
        "TMUX_TMPDIR": str(runtime),
        "AGENTOP_TMUX_SOCKET": "spec",
    })
    return subprocess.run(
        [
            sys.executable, "-B", "-m", "pytest", "-c", str(SPECS / "pytest.ini"),
            "--basetemp", str(runtime / "pytest"),
            "-o", f"cache_dir={runtime / 'pytest-cache'}",
            *selection,
        ],
        cwd=workspace,
        env=env,
        check=False,
    ).returncode


if __name__ == "__main__":
    sys.exit(main())
