from __future__ import annotations

import json
import subprocess
import sys

from testsupport import REPO_ROOT
from testsupport.plugin_cli import write_cli_plugin


def test_data_dir_is_set_before_plugin_registration(tmp_path):
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    default = tmp_path / "home" / ".agentop"
    inherited = invocation / "inherited"
    selected = invocation / "selected state"
    for root in (default, inherited, selected):
        (root / "state").mkdir(parents=True)
        flags = {"p-paths": {"enabled": root != inherited}}
        (root / "state" / "plugins.json").write_text(json.dumps(flags))
        (root / "config.toml").write_text(f'name = "{root.name}"')
        (root / "harness_catalogue.json").write_text(json.dumps({"version": 1, "tools": {}, "root": root.name}))

    plugins = tmp_path / "plugins"
    write_cli_plugin(plugins, "p-paths", """
        import json
        import subprocess
        import sys

        from agentop.paths import data_dir
        from agentop.service.v3.common.instance import Config

        ROOT = data_dir()
        NAME = Config.load().name

        def probe(args):
            child = subprocess.run(
                [sys.executable, "-m", "agentop.cli", "harness-catalogue", "list", "--json"],
                cwd=ROOT.parent.parent, capture_output=True, text=True, check=True,
            )
            print(json.dumps([str(ROOT), NAME, json.loads(child.stdout)["root"], args.data_dir]))

        def register_cli(cli):
            assert cli.data_dir == ROOT / "plugins" / "p-paths"
            parser = cli.command("paths-probe", probe)
            parser.add_argument("--data-dir")
    """, cli=["paths-probe"])

    env = {
        "HOME": str(default.parent),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "AGENTOP_PLUGIN_DIRS": str(plugins),
    }

    def run(*options, command_args=("--data-dir", "plugin option")):
        return subprocess.run(
            [sys.executable, "-m", "agentop.cli", *options, "paths-probe", *command_args],
            cwd=invocation, env=env, capture_output=True, text=True, check=False,
        )

    result = run()
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [str(default), default.name, default.name, "plugin option"]

    env["AGENTOP_HOME"] = inherited.name
    result = run(command_args=())
    assert result.returncode == 1
    assert "plugin is disabled" in result.stderr

    result = run("--data-dir", selected.name)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [str(selected), selected.name, selected.name, "plugin option"]

    env["AGENTOP_HOME"] = selected.name
    result = run()
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [str(selected), selected.name, selected.name, "plugin option"]
