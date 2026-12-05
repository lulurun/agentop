"""Run the source checkout's behavior specs."""

import os
import subprocess
import sys
import tempfile
from importlib.util import find_spec
from pathlib import Path

from agentop.paths import DEFAULT_HOME, HOME_ENV, data_dir
from agentop.plugin_manifest import (
    DEFAULT_ROOT,
    DIRS_ENV,
    ManifestError,
    plugin_folders,
    read_manifest,
)

NO_TESTS_COLLECTED = 5  # pytest.ExitCode.NO_TESTS_COLLECTED


def run_specs(target: str | None, work_dir: str | None = None) -> int:
    root = Path(__file__).resolve().parents[2]
    specs = root / "spec"
    config = specs / "pytest.ini"
    if not config.is_file() or not (root / "pyproject.toml").is_file():
        print(
            "agentop spec: source specs unavailable. Use an editable install from a source checkout containing spec/.",
            file=sys.stderr,
        )
        return 1

    selection = specs
    options = []
    if target == "core":
        options = ["--ignore", str(specs / "plugins")]
    elif target is not None:
        try:
            plugin_ids = {
                read_manifest(folder).id
                for folder in plugin_folders([DEFAULT_ROOT])
                if (folder / "plugin.toml").is_file()
            }
        except ManifestError as exc:
            print(f"agentop spec: cannot read bundled plugin manifests: {exc}", file=sys.stderr)
            return 1
        if target not in plugin_ids:
            choices = ", ".join(["core", *sorted(plugin_ids)])
            print(f"agentop spec: unknown target {target!r}. Choose {choices}.", file=sys.stderr)
            return 2
        selection = specs / "plugins" / target

    if find_spec("pytest") is None:
        print(
            "agentop spec: pytest is required. From the source checkout, run python -m pip install -e '.[dev]'.",
            file=sys.stderr,
        )
        return 1

    status = NO_TESTS_COLLECTED
    if selection.is_dir():
        status = _run_pytest(root, config, selection, options, work_dir)
    if status == NO_TESTS_COLLECTED:
        label = "all" if target is None else target
        print(f"agentop spec: no specs collected for target {label!r} (exit 5).")
    return status


def _run_pytest(root: Path, config: Path, selection: Path, options: list[str], work_dir: str | None) -> int:
    try:
        outer = data_dir().resolve()
        workspace = (outer / ".spec" if work_dir is None else Path(work_dir).expanduser()).resolve()
        state = workspace / ".agentop"
        agentop_roots = {outer, Path(DEFAULT_HOME).expanduser().resolve()}
        if workspace in agentop_roots or state in agentop_roots or state.is_symlink():
            raise ValueError("choose a workspace with a separate, non-symlinked .agentop folder")
        state.mkdir(parents=True, exist_ok=True)
        # Pytest clears its basetemp. Give it a fresh path reserved for this run.
        runtime = Path(tempfile.mkdtemp(prefix="run-", dir=workspace))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"agentop spec: cannot prepare workspace: {exc}", file=sys.stderr)
        return 1

    env = os.environ.copy()
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "TMUX", "TMUX_PANE", DIRS_ENV):
        env.pop(name, None)
    python_path = [str(root / "src")]
    if inherited := env.get("PYTHONPATH"):
        python_path.append(inherited)
    env.update({
        HOME_ENV: str(state),
        # The caller's own data folder, which specs only read.
        "AGENTOP_SPEC_OUTER": str(outer),
        "PYTHONPATH": os.pathsep.join(python_path),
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
            sys.executable, "-B", "-m", "pytest", "-c", str(config),
            "--basetemp", str(runtime / "pytest"),
            "-o", f"cache_dir={runtime / 'pytest-cache'}",
            *options, str(selection),
        ],
        cwd=workspace,
        env=env,
        check=False,
    ).returncode
