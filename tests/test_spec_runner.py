import os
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
    for name in ("pytest.ini", "conftest.py"):
        shutil.copyfile(ROOT / "spec" / name, checkout / "spec" / name)
    shutil.copyfile(ROOT / "pyproject.toml", checkout / "pyproject.toml")
    for folder in plugin_folders([DEFAULT_ROOT]):
        if (folder / "plugin.toml").is_file():
            (checkout / "spec" / "plugins" / folder.name).mkdir(parents=True)
    monkeypatch.setenv("PYTHONPATH", str(checkout / "src"))
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "agentop-state"))
    monkeypatch.delenv("AGENTOP_PLUGIN_DIRS", raising=False)
    return checkout


def run_cli(checkout, *args, global_args=()):
    return subprocess.run(
        [sys.executable, "-B", "-m", "agentop.cli", *global_args, "spec", *args],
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
    [((), 4), (("--target", "core"), 2), (("--target", "email_code"), 1)],
)
def test_discovery_from_outside_checkout(spec_checkout, monkeypatch, args, count):
    write_test(spec_checkout, ".", "serial", "assert 'PYTEST_XDIST_WORKER' not in os.environ")
    write_test(spec_checkout, "sessions", "nested_core", "pass")
    write_test(spec_checkout, "plugins/dialogue", "other_plugin", "pass")
    write_test(spec_checkout, "plugins/email_code", "disabled_by_default", "pass")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n 2")
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    if args == ("--target", "email_code"):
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


@pytest.mark.parametrize("workspace_kind", ["default-home", "outer-env", "outer-option", "custom"])
def test_workspace_runtime_and_agentop_state(spec_checkout, monkeypatch, workspace_kind):
    invocation = spec_checkout.parent
    home = invocation / "os-home"
    ordinary = home / ".agentop"
    inherited = invocation / "agentop-state"
    outer = invocation / "outer state"
    custom = invocation / "custom workspace"
    for root in (ordinary, inherited, outer):
        (root / "state").mkdir(parents=True)
        (root / "state" / "plugins.json").write_text('{"memory": {"enabled": false}}')
        (root / "config.toml").write_text("invalid inherited config !!!")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENTOP_HOME", inherited.name)
    monkeypatch.setenv("TMPDIR", str(invocation / "outside-temp"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(invocation / "outside-cache"))
    monkeypatch.setenv("TMUX", "/bad/production/socket,123,0")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("AGENTOP_TMUX_SOCKET", "production")
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    ambient_plugin = invocation / "ambient-plugins" / "ambient"
    ambient_plugin.mkdir(parents=True)
    (ambient_plugin / "plugin.toml").write_text(
        'id = "ambient"\nname = "Ambient"\nversion = "1"\nplugin_api = 1\ncli = ["ambient"]\n'
    )
    outside_marker = invocation / "ambient-plugin-loaded"
    (ambient_plugin / "cli.py").write_text(f"from pathlib import Path\nPath({str(outside_marker)!r}).touch()")
    monkeypatch.setenv("AGENTOP_PLUGIN_DIRS", str(ambient_plugin.parent))

    args = ()
    global_args = ()
    if workspace_kind == "default-home":
        monkeypatch.delenv("AGENTOP_HOME")
        workspace = ordinary / ".spec"
    elif workspace_kind == "outer-env":
        workspace = inherited / ".spec"
    elif workspace_kind == "outer-option":
        workspace = outer / ".spec"
        global_args = ("--data-dir=" + outer.name,)
    else:
        workspace = custom
        args = ("--work-dir", workspace.name)

    workspace.mkdir(parents=True)
    (workspace / "keep.txt").write_text("keep across runs")
    (workspace / ".agentop").mkdir()
    (workspace / ".agentop" / "harness_catalogue.json").write_text('{"version": 1, "tools": {}}')

    (spec_checkout / "spec" / "test_isolation.py").write_text(
        """
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from agentop import paths
from agentop.core import tmux

def test_isolation(spec_workspace, agentop, tmp_path, pytestconfig, monkeypatch):
    workspace = spec_workspace
    assert Path.cwd() == workspace
    assert Path.home() == Path(os.environ["EXPECTED_HOME"])
    assert paths.data_dir() == workspace / ".agentop"
    assert "TMUX" not in os.environ and "TMUX_PANE" not in os.environ
    assert "AGENTOP_PLUGIN_DIRS" not in os.environ
    assert tmux.argv("list-sessions") == ["tmux", "-L", "spec", "list-sessions"]
    temporary = Path(tempfile.gettempdir())
    assert temporary.is_relative_to(workspace)
    assert Path(os.environ["TMUX_TMPDIR"]) == temporary
    assert Path(os.environ["XDG_CACHE_HOME"]).is_relative_to(workspace)
    assert tmp_path.is_relative_to(workspace)
    assert pytestconfig.cache.mkdir("isolation").is_relative_to(workspace)
    pytestconfig.cache.set("isolation/result", "cached")
    (tmp_path / "capture.log").write_text("temporary capture")
    with tempfile.NamedTemporaryFile(delete=False) as capture:
        capture.write(b"subprocess output")
    inherited = subprocess.run(
        [sys.executable, "-m", "agentop.cli", "harness-catalogue", "list", "--json"],
        capture_output=True, text=True, check=True,
    )
    assert '"tools": {}' in inherited.stdout
    # Even if a scenario changes this variable, the fixture supplies the isolated root.
    monkeypatch.setenv("AGENTOP_HOME", str(Path.home() / ".agentop"))
    monkeypatch.chdir(tmp_path)
    explicit = agentop("harness-catalogue", "list", "--json")
    assert '"tools": {}' in explicit.stdout
    agentop("service", "token")
    plugin = tmp_path / "plugins" / "generate"
    plugin.mkdir(parents=True)
    (plugin / "plugin.toml").write_text(
        'id = "generate"\\nname = "Generate"\\nversion = "1"\\nplugin_api = 1\\ncli = ["generate"]\\n'
    )
    (plugin / "cli.py").write_text(
        "from pathlib import Path\\n"
        "def register_cli(cli):\\n"
        "    cli.command('generate', lambda args: Path('generated.txt').write_text('workspace artifact'))\\n"
    )
    monkeypatch.setenv("AGENTOP_PLUGIN_DIRS", str(plugin.parent))
    agentop("generate")
"""
    )
    monkeypatch.setenv("EXPECTED_HOME", str(home))
    result = run_cli(spec_checkout, *args, global_args=global_args)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (workspace / "keep.txt").read_text() == "keep across runs"
    assert (workspace / "generated.txt").read_text() == "workspace artifact"
    assert (workspace / ".agentop" / "service.json").is_file()
    assert list(workspace.glob("run-*/pytest/**/capture.log"))
    assert list(workspace.glob("run-*/pytest-cache/v/isolation/result"))
    for root in (ordinary, inherited, outer):
        assert sorted(p.name for p in root.iterdir() if p != workspace) == ["config.toml", "state"]
        assert sorted(p.name for p in (root / "state").iterdir()) == ["plugins.json"]
        assert (root / "config.toml").read_text() == "invalid inherited config !!!"
    for pattern in ("__pycache__", "*.pyc", ".pytest_cache"):
        assert not list(spec_checkout.rglob(pattern))
    assert not (invocation / "outside-temp").exists()
    assert not (invocation / "outside-cache").exists()
    assert not outside_marker.exists()


def test_refuses_workspace_whose_agentop_root_points_to_production(spec_checkout):
    inherited = Path(os.environ["AGENTOP_HOME"])
    inherited.mkdir()
    marker = inherited / "keep"
    marker.touch()
    workspace = spec_checkout.parent / "symlinked"
    workspace.mkdir()
    (workspace / ".agentop").symlink_to(inherited, target_is_directory=True)

    result = run_cli(spec_checkout, "--work-dir", workspace.name)

    assert result.returncode == 1
    assert "non-symlinked" in result.stderr
    assert list(inherited.iterdir()) == [marker]
