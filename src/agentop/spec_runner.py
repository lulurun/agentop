"""Run the source checkout's behavior specs."""

import os
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

from agentop.plugin_manifest import (
    DEFAULT_ROOT,
    ManifestError,
    plugin_folders,
    read_manifest,
)

NO_TESTS_COLLECTED = 5  # pytest.ExitCode.NO_TESTS_COLLECTED


def run_specs(target: str | None) -> int:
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
        env = os.environ.copy()
        env.pop("PYTEST_ADDOPTS", None)
        status = subprocess.run(
            [sys.executable, "-m", "pytest", "-c", str(config), *options, str(selection)],
            cwd=root,
            env=env,
            check=False,
        ).returncode
    if status == NO_TESTS_COLLECTED:
        label = "all" if target is None else target
        print(f"agentop spec: no specs collected for target {label!r} (exit 5).")
    return status
