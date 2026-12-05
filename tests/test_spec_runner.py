import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agentop import spec_runner
from agentop.plugin_manifest import DEFAULT_ROOT, plugin_folders, read_manifest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def spec_checkout(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    shutil.copytree(ROOT / "src", checkout / "src", ignore=shutil.ignore_patterns("__pycache__"))
    (checkout / "spec").mkdir()
    shutil.copyfile(ROOT / "spec" / "pytest.ini", checkout / "spec" / "pytest.ini")
    shutil.copyfile(ROOT / "pyproject.toml", checkout / "pyproject.toml")
    for folder in plugin_folders([DEFAULT_ROOT]):
        if (folder / "plugin.toml").is_file():
            (checkout / "spec" / "plugins" / folder.name).mkdir(parents=True)
    monkeypatch.setenv("PYTHONPATH", str(checkout / "src"))
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "agentop-state"))
    monkeypatch.delenv("AGENTOP_PLUGIN_DIRS", raising=False)
    return checkout


def run_cli(checkout, *args):
    return subprocess.run(
        [sys.executable, "-m", "agentop.cli", "spec", *args],
        cwd=checkout.parent,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def write_test(checkout, directory, name, body):
    folder = checkout / "spec" / directory
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "test_scope.py").write_text(f"import os\n\ndef test_{name}():\n    {body}\n")


def test_scaffold_has_a_directory_for_every_bundled_plugin():
    ids = {
        read_manifest(folder).id
        for folder in plugin_folders([DEFAULT_ROOT])
        if (folder / "plugin.toml").is_file()
    }
    assert ids == {folder.name for folder in plugin_folders([ROOT / "spec" / "plugins"])}


@pytest.mark.parametrize(
    ("args", "count"),
    [((), 4), (("--target", "core"), 2), (("--target", "email-code"), 1)],
)
def test_discovery_from_outside_checkout(spec_checkout, monkeypatch, args, count):
    write_test(spec_checkout, ".", "serial", "assert 'PYTEST_XDIST_WORKER' not in os.environ")
    write_test(spec_checkout, "sessions", "nested_core", "pass")
    write_test(spec_checkout, "plugins/dialogue", "other_plugin", "pass")
    write_test(spec_checkout, "plugins/email-code", "disabled_by_default", "pass")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n 2")
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    if args == ("--target", "email-code"):
        write_test(spec_checkout, "sessions", "excluded_core", "assert False")
        write_test(spec_checkout, "plugins/dialogue", "excluded_plugin", "assert False")

    result = run_cli(spec_checkout, *args)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"{count} passed" in result.stdout


@pytest.mark.parametrize("target", ["../core", "no-such-plugin"])
def test_unknown_target(spec_checkout, target):
    result = run_cli(spec_checkout, "--target", target)

    assert result.returncode == 2
    assert f"unknown target {target!r}" in result.stderr
    assert "core" in result.stderr and "dialogue" in result.stderr


@pytest.mark.parametrize("target", [None, "core", "viewer"])
def test_empty_selection(spec_checkout, target):
    args = () if target is None else ("--target", target)
    result = run_cli(spec_checkout, *args)

    assert result.returncode == 5
    assert "no specs collected" in result.stdout


def test_preserves_pytest_failure_status(spec_checkout):
    write_test(spec_checkout, ".", "failure", "assert False")
    result = run_cli(spec_checkout)

    assert result.returncode == 1
    assert "1 failed" in result.stdout
    assert "no specs collected" not in result.stdout


def test_reports_missing_source_specs(spec_checkout):
    shutil.rmtree(spec_checkout / "spec")
    result = run_cli(spec_checkout)

    assert result.returncode == 1
    assert "source specs unavailable" in result.stderr


def test_reports_missing_pytest(monkeypatch, capsys):
    monkeypatch.setattr(spec_runner, "find_spec", lambda name: None)

    assert spec_runner.run_specs(None) == 1
    assert "pytest is required" in capsys.readouterr().err
