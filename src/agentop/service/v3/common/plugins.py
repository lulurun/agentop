"""The plugin loader: a plugin can fail, be removed or be disabled, and only its feature disappears.

`register(api)`'s contract, with its one exception for tightening a plugin's own session records: docs/0_12_00_plugins.md."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from agentop import paths
from agentop.core import transcripts
from agentop.jsonfile import move_aside, write_json_atomic
from agentop.plugin_manifest import (  # noqa: F401 - DEFAULT_ROOT and the rest are imported from here too
    DEFAULT_ROOT,
    LOGIN_SLOT,
    MODULE_PREFIX,
    PLUGIN_API,
    SUPPORTED_PLUGIN_APIS,
    UI_SLOTS,
    Manifest,
    ManifestError,
    incompatible_reason,
    is_enabled,
    plugin_folders,
    plugin_roots,
    read_flags,
    read_manifest,
)
from agentop.plugin_manifest import (
    data_dir as plugin_data_dir,
)

LOG = logging.getLogger(__name__)

REGISTER_TIMEOUT_SECONDS = 5.0
HANDLER_TIMEOUT_SECONDS = 10.0
# This many handler errors inside the window moves a plugin to `failed`.
MAX_HANDLER_ERRORS = 5
HANDLER_ERROR_WINDOW_SECONDS = 60.0

EVENTS = frozenset({"session.started", "session.exited", "session.closed", "scan"})

ENABLED, DISABLED, FAILED, INCOMPATIBLE = "enabled", "disabled", "failed", "incompatible"
RESTART_TO_RETRY = "Restart the service to try loading it again."


class PluginStore:
    """A plugin's own data: one JSON file, `~/.agentop/plugins/{id}/store.json`."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> Any:
        """The saved data, or None if nothing has been saved."""
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return None

    def save(self, data: Any) -> None:
        write_json_atomic(self.path, data)


class PluginAPI:
    """What `register(api)` gets: a narrow surface, not the service internals."""

    def __init__(self, plugin: Plugin, host: PluginHost):
        self._plugin = plugin
        self._host = host
        self.id = plugin.id
        self.router = APIRouter()
        # Routes that need no client token, for signing in. Only a plugin whose
        # manifest names the `login` slot may add them (see sign_in).
        self.public_router = APIRouter()
        # The same two for /api/v3, served at /api/v3/plugin/{id}/.
        self.routes = APIRouter()
        self.public_routes = APIRouter()
        self.log = logging.getLogger(f"{MODULE_PREFIX}.{plugin.id}")
        # The plugin's own folder, for files of its own. Made when first written to.
        self.data_dir = plugin_data_dir(host.data_dir, plugin.id)
        self.store = PluginStore(self.data_dir / "store.json")
        self._handlers: list[tuple[str, Callable]] = []
        self._tasks: list[Callable] = []
        self._on_disable: list[Callable] = []
        self._transcript_archive: Path | None = None

    def offer_transcript_archive(self, root: Path) -> None:
        """Offer a copy of the tools' transcripts, a folder per tool in each tool's own layout.

        While the plugin is on, the app finds a transcript there when the tool has deleted its own.
        """
        self._transcript_archive = root

    def on(self, event: str, handler: Callable) -> None:
        """Call `handler(payload)` on a core event. It runs off the event loop, in isolation."""
        if event not in EVENTS:
            raise ValueError(f"Unknown event '{event}'. Known: {', '.join(sorted(EVENTS))}")
        if inspect.iscoroutinefunction(handler):
            raise TypeError("Event handlers must be plain functions; they run in a thread")
        self._handlers.append((event, handler))

    def task(self, factory: Callable) -> None:
        """Run `factory()`, an async function, as a supervised background task.

        A function rather than a coroutine, so that it can be started again
        when the plugin is enabled again. If it raises, the plugin fails.
        """
        if not inspect.iscoroutinefunction(factory):
            raise TypeError("api.task takes an async function, not a coroutine")
        self._tasks.append(factory)

    def on_disable(self, handler: Callable) -> None:
        """Call `handler()` when the user turns the plugin off, to wind down work it started.

        Not called when the service stops: work that outlives the service, such
        as a process the plugin started, keeps running then. It runs off the
        event loop, after the plugin is already off, and is not waited for.
        """
        if inspect.iscoroutinefunction(handler):
            raise TypeError("on_disable handlers must be plain functions; they run in a thread")
        self._on_disable.append(handler)

    @property
    def status_feed(self):
        return self._host.status_feed

    @property
    def status_monitor(self):
        return self._host.stream.monitor

    @property
    def status_socket_path(self):
        from agentop.core.feed import socket_path

        return socket_path(self._host.flags_path.parent)

    def sessions(self) -> list[dict]:
        """A snapshot of the session list. Changing it changes nothing."""
        return self._host.stream.list()

    def session(self, session_id: str) -> dict | None:
        """A live session's row, or else a past one's (tool, session_id, cwd), for reading its files."""
        from agentop.core import history

        return self._host.stream.get(session_id) or history.record(session_id)

    def work_dir(self, session_id: str) -> Path:
        """The folder a session, running or ended, works in. Raises HTTPException 404."""
        row = self.session(session_id)
        if row is None:
            raise HTTPException(404, "Session not found")
        if not row.get("cwd"):
            raise HTTPException(404, "This session has no directory")
        return Path(row["cwd"])

    @staticmethod
    def is_project_folder(root: Path) -> bool:
        return Path(root).resolve().parent == Path(paths.projects_dir()).resolve()

    @staticmethod
    def inside(root: Path, relative: str) -> Path:
        """A path in a work dir, refusing one outside it, or in a project's own records when the work dir is a project's folder."""
        from agentop import files, projects

        real_root, target = files.resolve_inside(str(root), relative)
        if (target != real_root and PluginAPI.is_project_folder(real_root)
                and projects.META_DIR in target.relative_to(real_root).parts):
            raise files.OutsideRoot(relative)
        return target

    def work_dir_route(self, path: str, router: APIRouter | None = None, **route):
        """A GET route given the folder `?session=` works in as `root`, and never a path from the client.

        A missing folder or file is 404, one outside it or unreadable 403.
        """
        from agentop import files

        def decorate(handler):
            signature = inspect.signature(handler, eval_str=True)
            rest = [p.replace(kind=inspect.Parameter.KEYWORD_ONLY) for name, p in signature.parameters.items() if name != "root"]

            async def endpoint(session: str, **kwargs):
                root = self.work_dir(session)
                try:
                    return await handler(root, **kwargs)
                except files.OutsideRoot:
                    raise HTTPException(403, "That path is outside the session's directory") from None
                except FileNotFoundError:
                    raise HTTPException(404, "No such file or directory") from None
                except PermissionError:
                    raise HTTPException(403, "Permission denied") from None

            session = inspect.Parameter("session", inspect.Parameter.KEYWORD_ONLY, annotation=str)
            endpoint.__signature__ = signature.replace(parameters=[session, *rest])
            endpoint.__name__ = handler.__name__
            endpoint.__doc__ = handler.__doc__
            (router or self.router).get(path, **route)(endpoint)
            return handler

        return decorate

    async def installed_tools(self) -> list[str]:
        from agentop import agentclis

        return [t.name for t in await asyncio.to_thread(agentclis.installed, agentclis.AGENTS)]

    async def check_coordinator_tool(self, name: str, tool: str) -> None:
        """Raise projects.ProjectError unless `tool` can start the project's Coordinator; changes nothing."""
        from agentop import ops, projects
        from agentop.results import OpsError

        available = await self.installed_tools()
        if tool not in available:
            raise projects.ProjectError(f"{tool or 'No tool'} is not an installed agent tool")
        # Creating an existing one fails anyway, saying why; only a kept folder may still have a Coordinator running.
        if await asyncio.to_thread(projects.exists, name):
            return
        try:
            ops.check_coordinator_tool(name, tool, available, self._host.stream.list())
        except OpsError as exc:
            raise projects.ProjectError(str(exc)) from None

    async def create_project(self, name: str, welcome: str = "", instructions: str = "", tool: str | None = None) -> dict:
        """Make a project the plugin owns and start its Coordinator, with `tool` when given; raises projects.ProjectError."""
        from agentop import projects

        available = await self.installed_tools()
        if tool is not None:
            await self.check_coordinator_tool(name, tool)
        from agentop.results import StartFailed

        found = await asyncio.to_thread(projects.create, name, self.id, welcome, instructions)
        try:
            await self._ensure_coordinator(name, available, creating=True, tool=tool)
        except StartFailed as exc:
            # The project stands; its Coordinator shows as failed, and can be started again.
            self.log.warning("%s's Coordinator didn't start: %s", name, exc)
            await self._host.stream.refresh()
        return found

    async def start_coordinator(self, name: str) -> dict | None:
        """Return a Projects Coordinator if running; other owners may start or resume one."""
        from agentop import agentclis

        tools = await asyncio.to_thread(agentclis.installed, agentclis.AGENTS)
        return await self._ensure_coordinator(name, [t.name for t in tools])

    async def _ensure_coordinator(self, name: str, available: list[str], **how) -> dict | None:
        """ops.ensure_coordinator, then its row once the stream has it. Raises OpsError or ProjectNotFound."""
        from agentop import ops

        session_id = await asyncio.to_thread(ops.ensure_coordinator, name, available, self._host.stream.list(), **how)
        if session_id is None:
            return None
        await self._host.stream.refresh()
        return self._host.stream.get(session_id) or {"id": session_id}

    def sign_in(self, name: str) -> dict:
        """Sign a new client in, as the service token does, and return its token.

        For a login plugin's public routes, once the plugin has decided the
        caller may sign in. The client is an ordinary one: it expires, is
        renewed, and is revoked like any other. Returns the `ClientToken` body.
        """
        if self._plugin.state != ENABLED:
            raise RuntimeError("The plugin is not enabled")
        if self._host.sign_in is None:
            raise RuntimeError("This service can't sign clients in")
        return self._host.sign_in(name)

    def emit(self, data: Any) -> None:
        """Send `{"type": "plugin", "id": ..., "data": ...}` to clients, for the plugin's UI."""
        if self._plugin.state == ENABLED:
            self._host.publish({"type": "plugin", "id": self.id, "data": data})


@dataclass
class Plugin:
    id: str
    folder: Path
    manifest: Manifest | None = None
    state: str = DISABLED
    error: str | None = None
    # Whether import and register were tried, and whether they succeeded.
    attempted: bool = False
    loaded: bool = False
    # Set by any failure, and cleared only by a restart.
    broken: bool = False
    last_error: str | None = None
    api: PluginAPI | None = None
    tasks: list[asyncio.Task] = field(default_factory=list)
    errors: deque = field(default_factory=deque)

    def info(self) -> dict:
        m = self.manifest
        return {
            "id": self.id,
            "name": m.name if m else self.id,
            "version": m.version if m else "",
            "description": m.description if m else "",
            "state": self.state,
            "error": self.error,
            "ui": list(m.ui) if m else [],
        }


class PluginHost:
    """Finds, loads, enables, and disables plugins, and keeps their list."""

    def __init__(self, stream, roots: list[Path] | None = None, data_dir: Path | None = None):
        self.stream = stream
        from agentop.core.feed import StatusFeed

        self.status_feed = getattr(stream, "feed", None) or StatusFeed()
        # Tests pass their own roots; the service always searches the built-in folder first.
        self.roots = roots if roots is not None else plugin_roots()
        base = data_dir or paths.data_dir()
        self.data_dir = base / "plugins"
        self.flags_path = base / "state" / "plugins.json"
        self.plugins: dict[str, Plugin] = {}
        self._app: FastAPI | None = None
        self._v3_app: FastAPI | None = None
        self._v3_auth: list = []
        self._auth: list = []
        # Signs a client in and returns its ClientToken body. Set by attach().
        self.sign_in: Callable[[str], dict] | None = None
        self._running: set[asyncio.Task] = set()
        transcripts.archive_roots = self.transcript_archives
        self._started = False

    # ------------------------------------------------------------------ lifecycle

    def attach(self, app: FastAPI, auth_dependencies: list, sign_in: Callable[[str], dict] | None = None) -> None:
        """Where plugin routes are mounted, the auth they inherit, and how a login plugin signs a client in."""
        self._app = app
        self._auth = auth_dependencies
        self.sign_in = sign_in

    def attach_v3(self, app: FastAPI, auth_dependencies: list, sign_in: Callable[[str], dict] | None = None) -> None:
        """Where plugins' /api/v3 routes are mounted and the auth they inherit; sign_in when attach() gave none, as a v3-only service."""
        self._v3_app = app
        self._v3_auth = auth_dependencies
        self.sign_in = self.sign_in or sign_in

    async def startup(self) -> None:
        self.plugins = {}
        flags = self._read_flags()
        for folder in self._folders():
            plugin = Plugin(folder.name, folder)
            self.plugins[plugin.id] = plugin
            try:
                plugin.manifest = read_manifest(folder)
            except ManifestError as exc:
                self._fail(plugin, str(exc), publish=False)
                continue
            reason = incompatible_reason(plugin.manifest.plugin_api)
            if reason:
                plugin.state = INCOMPATIBLE
                plugin.error = reason
                continue
            if is_enabled(plugin.manifest, flags):
                await self._load(plugin)
                if plugin.loaded:
                    self._open(plugin)
        self._started = True
        self.stream.add_listener(self._on_session_event)
        LOG.info(
            "Plugins: %s",
            ", ".join(f"{p.id} ({p.state})" for p in self.plugins.values()) or "none",
        )

    async def shutdown(self) -> None:
        self.stream.remove_listener(self._on_session_event)
        # Wakes plugin threads waiting on a session's status, so none outlives the service.
        self.status_feed.clear()
        for plugin in self.plugins.values():
            await self._cancel_tasks(plugin)
        for task in list(self._running):
            task.cancel()
        await asyncio.gather(*self._running, return_exceptions=True)

    # ------------------------------------------------------------------ reading

    def list(self) -> list[dict]:
        return [p.info() for p in sorted(self.plugins.values(), key=lambda p: p.id)]

    def get(self, plugin_id: str) -> dict | None:
        plugin = self.plugins.get(plugin_id)
        return plugin.info() if plugin else None

    def is_enabled(self, plugin_id: str) -> bool:
        plugin = self.plugins.get(plugin_id)
        return plugin is not None and plugin.state == ENABLED

    def login_methods(self) -> list[dict]:
        """The enabled plugins that are a way to sign in, for the sign-in screen."""
        return [
            {"id": p.id, "name": p.manifest.name}
            for p in sorted(self.plugins.values(), key=lambda p: p.id)
            if p.state == ENABLED and p.manifest is not None and LOGIN_SLOT in p.manifest.ui
        ]

    # ------------------------------------------------------------------ enable and disable

    async def set_enabled(self, plugin_id: str, enabled: bool) -> dict:
        plugin = self.plugins.get(plugin_id)
        if plugin is None:
            raise KeyError(plugin_id)
        if plugin.manifest is None:
            return plugin.info()  # a broken manifest has nothing to switch
        self._write_flag(plugin_id, enabled)
        if plugin.state == INCOMPATIBLE:
            return plugin.info()

        if not enabled:
            if plugin.state == ENABLED:
                await self._cancel_tasks(plugin)
                self._run_disable_handlers(plugin)
            plugin.state = DISABLED
            plugin.error = None
            plugin.errors.clear()
        elif plugin.state != ENABLED:
            if plugin.broken:
                # Half-initialised plugin state is kept out of the running service.
                plugin.state = FAILED
                plugin.error = f"{plugin.last_error} {RESTART_TO_RETRY}"
            elif plugin.loaded:
                self._open(plugin)
            else:
                await self._load(plugin)
                if plugin.loaded:
                    self._open(plugin)
            if plugin.state == ENABLED:
                # register() may have changed session records; clients see them before the next tick.
                try:
                    await self.stream.refresh()
                except Exception:
                    LOG.exception("Session refresh after enabling %s failed", plugin_id)
        self._publish_list()
        return plugin.info()

    # ------------------------------------------------------------------ internals

    def _folders(self) -> list[Path]:
        return plugin_folders(self.roots)

    async def _load(self, plugin: Plugin) -> None:
        """Import the plugin and call register(api), with a time limit."""
        plugin.attempted = True
        api = PluginAPI(plugin, self)
        try:
            await asyncio.wait_for(asyncio.to_thread(self._import_and_register, plugin, api), REGISTER_TIMEOUT_SECONDS)
            if (api.public_router.routes or api.public_routes.routes) and LOGIN_SLOT not in plugin.manifest.ui:
                raise PermissionError(f"Only a plugin with the '{LOGIN_SLOT}' UI slot may add public routes")
        except TimeoutError:
            self._fail(plugin, f"register() took longer than {REGISTER_TIMEOUT_SECONDS:g}s", publish=False)
            return
        except Exception as exc:
            LOG.exception("Plugin %s failed to load", plugin.id)
            self._fail(plugin, f"{type(exc).__name__}: {exc}", publish=False)
            return
        plugin.api = api
        plugin.loaded = True
        mounts = ((self._app, self._auth, f"/plugins/{plugin.id}", api.router, api.public_router),
                  (self._v3_app, self._v3_auth, f"/plugin/{plugin.id}", api.routes, api.public_routes))
        gate = self._gate(plugin.id)
        for app, auth, prefix, router, public in mounts:
            if app is None:
                continue
            if router.routes:
                app.include_router(router, prefix=prefix, dependencies=[*auth, Depends(gate)], include_in_schema=False)
            if public.routes:
                # No client token: the caller is signing in. Still 404 unless enabled.
                app.include_router(public, prefix=prefix, dependencies=[Depends(gate)], include_in_schema=False)

    def _import_and_register(self, plugin: Plugin, api: PluginAPI) -> None:
        name = f"{MODULE_PREFIX}.{plugin.id}"
        for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
            del sys.modules[key]
        init = plugin.folder / "__init__.py"
        spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[str(plugin.folder)])
        if spec is None or spec.loader is None or not init.exists():
            raise ImportError("No __init__.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
            register = getattr(module, "register", None)
            if not callable(register):
                raise TypeError("The plugin defines no register(api)")
            if inspect.iscoroutinefunction(register):
                raise TypeError("register(api) must be a plain function")
            register(api)
        except BaseException:
            sys.modules.pop(name, None)
            raise

    def _gate(self, plugin_id: str):
        def gate() -> None:
            if not self.is_enabled(plugin_id):
                raise HTTPException(404, "Not Found")

        return gate

    def _open(self, plugin: Plugin) -> None:
        plugin.state = ENABLED
        plugin.error = None
        plugin.errors.clear()
        for factory in plugin.api._tasks:
            task = asyncio.get_running_loop().create_task(self._supervise(plugin, factory))
            plugin.tasks.append(task)

    def _run_disable_handlers(self, plugin: Plugin) -> None:
        for handler in plugin.api._on_disable:
            task = asyncio.get_running_loop().create_task(self._run_disable_handler(plugin, handler))
            self._running.add(task)
            task.add_done_callback(self._running.discard)

    async def _run_disable_handler(self, plugin: Plugin, handler: Callable) -> None:
        try:
            await asyncio.to_thread(handler)
        except asyncio.CancelledError:
            raise
        except Exception:
            # The plugin is off already; there is nothing more to fail.
            plugin.api.log.exception("on_disable handler failed")

    async def _supervise(self, plugin: Plugin, factory: Callable) -> None:
        try:
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            plugin.api.log.exception("Task failed")
            self._fail(plugin, f"A background task failed: {type(exc).__name__}: {exc}")

    async def _cancel_tasks(self, plugin: Plugin) -> None:
        current = asyncio.current_task()
        tasks = [t for t in plugin.tasks if t is not current]
        plugin.tasks = []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _fail(self, plugin: Plugin, error: str, publish: bool = True) -> None:
        if plugin.state == FAILED:
            return
        LOG.warning("Plugin %s failed: %s", plugin.id, error)
        plugin.state = FAILED
        plugin.error = error
        plugin.broken = True
        plugin.last_error = error
        current = asyncio.current_task() if _in_loop() else None
        for task in plugin.tasks:
            if task is not current:
                task.cancel()
        plugin.tasks = []
        if publish:
            self._publish_list()

    # ------------------------------------------------------------------ events

    def publish(self, event: dict) -> None:
        self.stream.publish(event)

    def _publish_list(self) -> None:
        if self._started:
            self.publish({"type": "plugins"})

    def _on_session_event(self, event: str, payload: Any) -> None:
        """Called by the stream on the event loop. Starts handlers and never waits for them."""
        for plugin in self.plugins.values():
            if plugin.state != ENABLED:
                continue
            for name, handler in plugin.api._handlers:
                if name == event:
                    task = asyncio.get_running_loop().create_task(self._run_handler(plugin, handler, payload))
                    self._running.add(task)
                    task.add_done_callback(self._running.discard)

    async def _run_handler(self, plugin: Plugin, handler: Callable, payload: Any) -> None:
        try:
            await asyncio.wait_for(asyncio.to_thread(handler, payload), HANDLER_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            plugin.api.log.warning("Event handler took longer than %gs", HANDLER_TIMEOUT_SECONDS)
            self._count_error(plugin, "an event handler timed out")
        except Exception as exc:
            plugin.api.log.exception("Event handler failed")
            self._count_error(plugin, f"{type(exc).__name__}: {exc}")

    def _count_error(self, plugin: Plugin, last: str) -> None:
        now = time.monotonic()
        plugin.errors.append(now)
        while plugin.errors and now - plugin.errors[0] > HANDLER_ERROR_WINDOW_SECONDS:
            plugin.errors.popleft()
        if len(plugin.errors) >= MAX_HANDLER_ERRORS and plugin.state == ENABLED:
            self._fail(plugin, f"{len(plugin.errors)} event handler errors in a minute; the last: {last}")

    def transcript_archives(self) -> list[Path]:
        """The transcript archives enabled plugins offer (PluginAPI.offer_transcript_archive)."""
        return [
            p.api._transcript_archive
            for p in self.plugins.values()
            if p.state == ENABLED and p.api is not None and p.api._transcript_archive is not None
        ]

    # ------------------------------------------------------------------ flags

    def _read_flags(self) -> dict:
        flags = read_flags(self.flags_path)
        if flags is None:
            LOG.warning("%s can't be read; using each plugin's default", self.flags_path)
            return {}
        return flags

    def _write_flag(self, plugin_id: str, enabled: bool) -> None:
        # Not _read_flags: its {} for a file it can't read would be saved over every other plugin's flag.
        try:
            flags = json.loads(self.flags_path.read_text())
        except FileNotFoundError:
            flags = {}
        except ValueError:
            flags = None
        if not isinstance(flags, dict):
            move_aside(self.flags_path, "isn't valid plugin flags")
            flags = {}
        flags[plugin_id] = {**(flags.get(plugin_id) or {}), "enabled": enabled}
        write_json_atomic(self.flags_path, flags)


def _in_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False
