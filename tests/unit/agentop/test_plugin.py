from __future__ import annotations

import argparse
import json
import sys

import pytest

from agentop import plugin
from agentop.plugin import add_commands
from tests.support.plugin_cli import write_cli_plugin


def test_a_renamed_plugin_keeps_its_flag_and_folder(tmp_path):
    flags = tmp_path / "plugins.json"
    flags.write_text('{"email-code": {"enabled": true}}')
    assert plugin.read_flags(flags)["email_code"] == {"enabled": True}

    (tmp_path / "email-code").mkdir()
    (tmp_path / "email-code" / "config.toml").write_text("x")
    moved = plugin.data_dir(tmp_path, "email_code")
    assert moved == tmp_path / "email_code" and (moved / "config.toml").read_text() == "x"
    assert not (tmp_path / "email-code").exists()


GREET = """
    from .words import HELLO

    def register_cli(cli):
        parser = cli.command("greet", lambda args: print(HELLO, args.who, cli.data_dir.name), help="Say hello")
        parser.add_argument("who")
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "home"))
    root = tmp_path / "plugins"
    root.mkdir()
    # Each test's plugins are new modules.
    for name in [m for m in sys.modules if m.startswith("agentop.plugins.p-")]:
        monkeypatch.delitem(sys.modules, name)
    return root


def build(root, flags=None, reserved=("list", "serve")):
    parser = argparse.ArgumentParser(prog="agentop")
    sub = parser.add_subparsers(dest="command")
    for name in reserved:
        sub.add_parser(name)
    flags_path = root.parent / "flags.json"
    flags_path.write_text(json.dumps(flags or {}))
    handlers = add_commands(sub, set(reserved), roots=[root], flags_path=flags_path)
    return parser, handlers


def run(root, *argv, **kwargs):
    parser, handlers = build(root, **kwargs)
    args = parser.parse_args(argv)
    handlers[args.command](args)


def test_an_enabled_plugin_adds_its_command_without_running_init(env, capsys):
    folder = write_cli_plugin(env, "p-greet", GREET, cli=["greet"])
    (folder / "words.py").write_text("HELLO = 'hello'\n")
    run(env, "greet", "world")
    assert capsys.readouterr().out == "hello world p-greet\n"


def test_a_disabled_plugin_keeps_its_command_and_says_how_to_enable_it(env):
    write_cli_plugin(env, "p-greet", GREET, cli=["greet"])
    with pytest.raises(SystemExit, match="disabled.*Settings → Plugins"):
        run(env, "greet", "anything", "--at-all", flags={"p-greet": {"enabled": False}})


def test_default_enabled_false_counts_as_disabled(env):
    write_cli_plugin(env, "p-greet", GREET, cli=["greet"], default_enabled=False)
    with pytest.raises(SystemExit, match="disabled"):
        run(env, "greet")


def test_an_incompatible_plugin_says_so(env):
    write_cli_plugin(env, "p-greet", GREET, cli=["greet"], plugin_api=99)
    with pytest.raises(SystemExit, match="plugin API 99"):
        run(env, "greet")


def test_a_failing_cli_py_loses_only_its_own_commands(env, capsys):
    write_cli_plugin(env, "p-broken", "raise ValueError('boom')\n", cli=["broken"])
    folder = write_cli_plugin(env, "p-greet", GREET, cli=["greet"])
    (folder / "words.py").write_text("HELLO = 'hi'\n")
    with pytest.raises(SystemExit, match="failed to load: ValueError: boom"):
        run(env, "broken")
    run(env, "greet", "you")
    assert capsys.readouterr().out.startswith("hi you")


def test_a_plugin_that_fails_part_way_adds_nothing(env):
    half = """
        def register_cli(cli):
            cli.command("one", lambda args: print("one"))
            raise RuntimeError("then it broke")
    """
    write_cli_plugin(env, "p-half", half, cli=["one"])
    parser, handlers = build(env)
    with pytest.raises(SystemExit, match="then it broke"):
        handlers["one"](parser.parse_args(["one"]))


def test_a_command_the_manifest_does_not_name_is_refused(env):
    sneaky = """
        def register_cli(cli):
            cli.command("other", lambda args: None)
    """
    write_cli_plugin(env, "p-sneaky", sneaky, cli=["named"])
    parser, handlers = build(env)
    assert "other" not in handlers
    with pytest.raises(SystemExit, match="not among the commands"):
        handlers["named"](parser.parse_args(["named"]))


def test_a_named_command_never_added_says_so(env):
    write_cli_plugin(env, "p-lazy", "def register_cli(cli):\n    pass\n", cli=["lazy"])
    with pytest.raises(SystemExit, match="names 'lazy' but does not add it"):
        run(env, "lazy")


def test_no_cli_py_is_a_failure(env):
    write_cli_plugin(env, "p-nofile", None, cli=["nofile"])
    with pytest.raises(SystemExit, match="no cli.py"):
        run(env, "nofile")


def test_a_core_command_keeps_its_name(env):
    takeover = """
        def register_cli(cli):
            cli.command("mine", lambda args: print("mine"))
    """
    write_cli_plugin(env, "p-takeover", takeover, cli=["list", "mine"])
    parser, handlers = build(env)
    assert "list" not in handlers and "mine" in handlers


def test_two_plugins_with_one_name_the_first_keeps_it(env, capsys):
    write_cli_plugin(env, "p-a", "def register_cli(cli):\n    cli.command('same', lambda args: print('a'))\n", cli=["same"])
    write_cli_plugin(env, "p-b", "def register_cli(cli):\n    cli.command('same', lambda args: print('b'))\n", cli=["same"])
    run(env, "same")
    assert capsys.readouterr().out == "a\n"


def test_a_missing_or_broken_manifest_adds_nothing(env):
    (env / "p-empty").mkdir()
    (env / "p-bad").mkdir()
    (env / "p-bad" / "plugin.toml").write_text("not toml [")
    _, handlers = build(env)
    assert handlers == {}


def test_bad_command_names_are_a_manifest_error(env):
    write_cli_plugin(env, "p-bad", GREET, cli=["Bad Name"])
    _, handlers = build(env)
    assert handlers == {}


def test_the_built_in_folder_is_always_searched_first(tmp_path, monkeypatch):
    monkeypatch.delenv(plugin.DIRS_ENV, raising=False)
    assert plugin.plugin_roots() == [plugin.DEFAULT_ROOT]
    one, two = tmp_path / "one", tmp_path / "two"
    monkeypatch.setenv(plugin.DIRS_ENV, f"{one}::{two}:{one}:{plugin.DEFAULT_ROOT}")
    assert plugin.plugin_roots() == [plugin.DEFAULT_ROOT, one, two]
