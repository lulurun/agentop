"""What the core does with a plugin without the service: read its manifest and saved flag, and add its `agentop` commands.

Every `agentop` command imports this, so it imports nothing heavy. See docs/0_12_00_plugins.md."""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import re
import sys
import tomllib
import types
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentop import paths

LOG = logging.getLogger(__name__)

# The plugin API this core offers. A plugin declares the version it was written for.
PLUGIN_API = 1
SUPPORTED_PLUGIN_APIS = range(1, PLUGIN_API + 1)

DEFAULT_ROOT = Path(__file__).resolve().parent / "plugins"
# More folders to find plugins in, separated by ':'. The built-in folder is always searched first.
DIRS_ENV = "AGENTOP_PLUGIN_DIRS"
MODULE_PREFIX = "agentop.plugins"

UI_SLOTS = frozenset({"session-badge", "feature", "right-panel", "settings-section", "file-viewer", "login", "terminal-input"})
# The slot that makes a plugin a way to sign in. Only such a plugin may have public routes.
LOGIN_SLOT = "login"

_ID = re.compile(r"[a-z0-9_-]+")
# Plugins whose id changed, old to new: their saved flag and data folder follow them.
RENAMED = {"email-code": "email_code"}
# A command name: what follows `agentop`.
_COMMAND = re.compile(r"[a-z][a-z0-9-]*")


class ManifestError(Exception):
    pass


@dataclass(frozen=True)
class Manifest:
    id: str
    name: str
    version: str
    description: str
    plugin_api: int
    default_enabled: bool
    ui: tuple[str, ...]
    # The `agentop` commands the plugin adds. Named here so the CLI can list a
    # disabled or failed plugin's commands without running its code.
    cli: tuple[str, ...]


def read_manifest(folder: Path) -> Manifest:
    """Read and check a plugin.toml without running any of the plugin's code."""
    try:
        data = tomllib.loads((folder / "plugin.toml").read_text())
    except FileNotFoundError:
        raise ManifestError("No plugin.toml") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError(f"plugin.toml can't be read: {exc}") from None

    def need(key: str, kind: type, default: Any = None):
        value = data.get(key, default)
        # bool is an int in Python, so check it first.
        if value is None or (kind is int and isinstance(value, bool)) or not isinstance(value, kind):
            raise ManifestError(f"plugin.toml: '{key}' must be a {kind.__name__}")
        return value

    def names(key: str) -> list[str]:
        value = need(key, list, [])
        if not all(isinstance(item, str) for item in value):
            raise ManifestError(f"plugin.toml: '{key}' must be a list of names")
        return value

    plugin_id = need("id", str)
    if not _ID.fullmatch(plugin_id):
        raise ManifestError("plugin.toml: 'id' may only contain a-z, 0-9, '_' and '-'")
    if plugin_id != folder.name:
        raise ManifestError(f"plugin.toml: 'id' is '{plugin_id}' but the folder is '{folder.name}'")
    ui = names("ui")
    unknown = sorted(set(ui) - UI_SLOTS)
    if unknown:
        raise ManifestError(f"plugin.toml: unknown UI slot {', '.join(unknown)}")
    cli = names("cli")
    bad = [name for name in cli if not _COMMAND.fullmatch(name)]
    if bad:
        raise ManifestError(f"plugin.toml: bad command name {', '.join(bad)}: a-z, 0-9 and '-', starting with a letter")
    return Manifest(
        id=plugin_id,
        name=need("name", str),
        version=need("version", str),
        description=need("description", str, ""),
        plugin_api=need("plugin_api", int),
        default_enabled=need("default_enabled", bool, True),
        ui=tuple(ui),
        cli=tuple(dict.fromkeys(cli)),
    )


def plugin_roots() -> list[Path]:
    """The folders plugins are found in: the built-in one, then each one in AGENTOP_PLUGIN_DIRS."""
    roots = [DEFAULT_ROOT]
    for part in os.environ.get(DIRS_ENV, "").split(os.pathsep):
        root = Path(part).expanduser().resolve() if part.strip() else None
        if root is not None and root not in roots:
            roots.append(root)
    return roots


def plugin_folders(roots: list[Path]) -> list[Path]:
    """The folders under the roots that may be plugins. When two share a name, the first root's wins."""
    folders: dict[str, Path] = {}
    for root in roots:
        try:
            entries = sorted(root.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            continue
        for entry in entries:
            # __pycache__, hidden folders, and stray files are not plugins.
            if not entry.is_dir() or entry.name.startswith(("_", ".")):
                continue
            if entry.name in folders:
                LOG.warning("Plugin folder %s skipped: %s has the same name", entry, folders[entry.name])
                continue
            folders[entry.name] = entry
    return list(folders.values())


def incompatible_reason(version: int) -> str | None:
    """Why a plugin written for this plugin API can't run here, or None if it can."""
    if version in SUPPORTED_PLUGIN_APIS:
        return None
    side = "the plugin" if version < SUPPORTED_PLUGIN_APIS.start else "agentop"
    return f"Written for plugin API {version}; this agentop supports {PLUGIN_API}. Update {side}."


def read_flags(path: Path) -> dict | None:
    """The saved enabled flags, {} when none are saved, or None when the file can't be read."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for old, new in RENAMED.items():
        if old in data and new not in data:
            data[new] = data[old]
    return data


def data_dir(base: Path, plugin_id: str) -> Path:
    """The plugin's own folder under `base`, moved there from its old id's folder once."""
    folder = base / plugin_id
    for old, new in RENAMED.items():
        if new == plugin_id and not folder.exists() and (base / old).is_dir():
            try:
                (base / old).rename(folder)
            except OSError as exc:
                LOG.warning("Can't move %s to %s: %s", base / old, folder, exc)
                return base / old
    return folder


def is_enabled(manifest: Manifest, flags: dict) -> bool:
    flag = flags.get(manifest.id)
    if isinstance(flag, dict) and isinstance(flag.get("enabled"), bool):
        return flag["enabled"]
    return manifest.default_enabled


Handler = Callable[[argparse.Namespace], None]


@dataclass
class _Command:
    name: str
    handler: Handler
    parser: argparse.ArgumentParser
    options: dict


class PluginCli:
    """What `register_cli(cli)` gets: its own folder, and a way to add the commands its manifest names."""

    def __init__(self, manifest: Manifest, data_dir: Path):
        self.id = manifest.id
        self.name = manifest.name
        # The plugin's own folder, ~/.agentop/plugins/{id}/, the same one the service gives it.
        self.data_dir = data_dir
        self._allowed = manifest.cli
        self._commands: dict[str, _Command] = {}

    def command(self, name: str, handler: Handler, **options) -> argparse.ArgumentParser:
        """Add `agentop <name>`, run by handler(args). Returns the parser to add arguments to.

        options are ArgumentParser's: help, description, epilog, formatter_class.
        """
        if name not in self._allowed:
            raise ValueError(f"'{name}' is not among the commands plugin.toml names: {', '.join(self._allowed)}")
        if name in self._commands:
            raise ValueError(f"'{name}' was added twice")
        # Detached until register_cli returns, so a plugin that fails part way adds nothing.
        parser = argparse.ArgumentParser(prog=f"agentop {name}", add_help=False)
        self._commands[name] = _Command(name, handler, parser, options)
        return parser


def add_commands(
    subparsers: argparse._SubParsersAction,
    reserved: set[str],
    roots: list[Path] | None = None,
    flags_path: Path | None = None,
) -> dict[str, Handler]:
    """Add every plugin's commands to the CLI. Returns each command's handler, by name.

    reserved holds the core's own command names, which no plugin may take.
    """
    flags = read_flags(flags_path or paths.state_dir() / "plugins.json") or {}
    handlers: dict[str, Handler] = {}
    taken = set(reserved)
    for folder in plugin_folders(roots if roots is not None else plugin_roots()):
        try:
            manifest = read_manifest(folder)
        except ManifestError:
            continue  # No manifest, no names: nothing to list.
        # A core command, or one an earlier plugin took, keeps its name.
        names = [n for n in manifest.cli if n not in taken]
        if not names:
            continue
        taken.update(names)
        reason = incompatible_reason(manifest.plugin_api)
        if reason is None and not is_enabled(manifest, flags):
            reason = f"The {manifest.name} plugin is disabled. Enable it in the app, on the Status page of this service."
        commands: dict[str, _Command] = {}
        if reason is None:
            try:
                commands = _register(folder, manifest)
            except Exception as exc:  # noqa: BLE001 - whatever a plugin raises only loses its commands
                reason = f"The {manifest.name} plugin's commands failed to load: {type(exc).__name__}: {exc}"
        for name in names:
            command = commands.get(name)
            if command is not None:
                subparsers.add_parser(name, parents=[command.parser], **command.options)
                handlers[name] = command.handler
                continue
            why = reason or f"The {manifest.name} plugin names '{name}' but does not add it."
            stub = subparsers.add_parser(name, help=f"(unavailable) from the {manifest.name} plugin")
            # Whatever was typed after it, the answer is the same.
            stub.add_argument("rest", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
            handlers[name] = _unavailable(why)
    return handlers


def _register(folder: Path, manifest: Manifest) -> dict[str, _Command]:
    """Import the plugin's cli.py, without its __init__.py, and call register_cli."""
    cli_file = folder / "cli.py"
    if not cli_file.is_file():
        raise ImportError("plugin.toml names commands, but there is no cli.py")
    package = f"{MODULE_PREFIX}.{manifest.id}"
    if package not in sys.modules:
        # A bare package, so cli.py's relative imports (from .messages import …)
        # find the plugin's modules, while the __init__.py, which is the
        # service's side and imports FastAPI, does not run.
        shell = types.ModuleType(package)
        shell.__path__ = [str(folder)]
        shell.__package__ = package
        sys.modules[package] = shell
    name = f"{package}.cli"
    spec = importlib.util.spec_from_file_location(name, cli_file)
    if spec is None or spec.loader is None:
        raise ImportError(f"{cli_file} can't be imported")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    register = getattr(module, "register_cli", None)
    if not callable(register):
        raise TypeError("cli.py defines no register_cli(cli)")
    cli = PluginCli(manifest, data_dir(paths.plugins_dir(), manifest.id))
    register(cli)
    return cli._commands


def _unavailable(reason: str) -> Handler:
    def handler(args: argparse.Namespace) -> None:
        raise SystemExit(f"agentop {args.command}: {reason}")

    return handler
