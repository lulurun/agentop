# Core: sessions, agents in tmux, and projects

Status: **proposal**. Nothing here is built yet. It is the boundary and the interface to refactor toward.

## 1 What the core is

The core has two public parts:

- **`agentop.core`**: sessions. The only code that touches an agent's process or its tmux session, and the one record of every session agentop started, running or ended.
- **`agentop.projects`**: projects. A project's record and its folder, and the sessions that belong to it (section 5). It is built on `agentop.core`, never the other way round.

`agentop.core` does seven things:

| Verb | What it means |
|------|---------------|
| start | Create the tmux session, launch the tool in it with the hook flags, wait until the tool's process is there |
| stop | Interrupt, `/exit`, wait, then kill the tmux session |
| clear | Submit the tool's clear command when the agent is idle with an empty input line, and confirm the new conversation |
| send | Type a prompt (or a command such as `/clear`, `/exit`, or keys) into the agent, safely |
| read | The screen, the scrollback, and, when the tool records one, the conversation as messages |
| status | Whether the agent is `IDLE` or `NON_IDLE`, from the tool's hooks when it has them, else from the screen |
| history | Keep the record of each session after it ends: list them, read their conversations and stats, resume one, delete one |

and it tells whoever listens when any of those happen (section 4).

Above the core is **`agentop.ops`** (section 6): convenient operations, each a series of core and project calls. Everything else is built from those three: the start probe and model routing, the Memory archive, the service and its API, the CLI, and every plugin.

The core drives only the agents it started. Agents run by hand, in a terminal agentop didn't open, are out of scope: not listed, not watched (today's `scanner.py` process detection for them goes away, and the app stops showing them).

### 1.1 Layers

Today's docs call everything that is not a plugin "the core" ([0_03_architecture.md](0_03_architecture.md#core-and-plugins)). After this change there are four layers:

```
 callers      cli.py · service/ (API, WebSockets, SessionStore) · plugins (changes, viewer, dialogue, projects, project-relay, input, attention, memory, ...)
   │            call ops, projects and core; plugins also get the service's PluginAPI (routes, store, events)
 ops          agentop.ops: convenient operations, each a series of core and project calls; no state of its own
   │
 projects     agentop.projects: projects and their folders (today's projects.py)
   │
 core         agentop.core: sessions (tmux, launch, control, status, records, history, transcripts, drivers)
```

Helpers beside ops that aren't about running agents (`starting.py`'s probe and routing, `cli_models.py`, `files.py`, the rest of `agentclis/`) stay where they are and are called by ops or the callers.

"Core" from here on means `agentop.core` plus `agentop.projects`; the docs' old use (everything not a plugin) is gone.

## 2 The boundary

### 2.1 What moves into `agentop/core/`

| Today | In the core | Why |
|-------|-------------|-----|
| `tmux.py` (all of it: `Session`, `PromptPane`, `StopPane`, `CapturePane`, targets, socket) | `core/tmux.py`, private | Only the core runs tmux |
| `launcher.py` | `core/launch.py` | start |
| `agent_instance.py` (`stop`, `agent_running`, `wait_for_exit`) | `core/control.py` | stop |
| `actor.py` (send, wait for idle, scrollback) | `core/agent.py` (`send_message`, `wait`, `screen`, `scrollback`) | send, read, status; the Actor goes away |
| `agentclis/base.py` `typing()`, `recent_owner_input()`, `deliver`, `send_text`, `clear_context`, `draft`, `cleared`, `busy`, `input_problem` | `core/control.py`, and the per-tool parts in the driver | send, clear |
| `signals.py`, `signal_hook.py` | `core/status/hooks.py` | status, from the tool |
| `plugins/attention` `Watcher`, `list_panes`, `capture`, `Screen`, `ScreenFallback` | `core/status/monitor.py` | status, from the screen. Idle or not is a core fact, not a plugin's |
| `status_feed.py` and `plugins/attention/bridge.py` (the feed socket) | `core/events.py` | other processes (CLI, dialogue runner) hear events |
| `ops.clear` (on the `spec` branch) | `core.clear` | clear |
| `registry.py`: the per-project `sessions.json` files, the lock, pruning | `core/records.py`, one file (section 3.6) | every session is the core's; history needs its record after it ends |
| `history.py` (`list_history`, `past_sessions`, `resolve_agent_ids`, `last_active`, `record`) | `core/history.py` | history |
| `transcripts.py` (`transcript_files` with the archive fallback, `transcript_stats`, `read_conversation`) | `core/transcripts.py` | read, for running and ended sessions |
| `ops.resume_session`, `ops.delete_saved_session` | `PastSession.resume`, `PastSession.delete` | history |
| From each `AgentCli`: `matches`, `binary`, `launch_cmd`, `start_cmd`, `get_resume_cmd`, `_build_cmd`, `start_timeout`, `mouse`, `post_start_hook`, `settle_paste`, `settle_command`, `clear_command`, `prompt_mark`, `prompt_tail`, `banner`, `busy_marker`, `idle_seconds`, `conversation_id`, `transcript_files`, `conversation_reader`, `session_id_after`, `new_session_id`, `delete_session`, `side_conversation`, `token_usage` | `core/drivers/<tool>.py`, a `Driver` (section 3.4) | what differs between tools while one runs, and how each keeps its conversations |

### 2.2 What stays outside

| Stays | Where | Talks to the core by |
|-------|-------|----------------------|
| The rest of `AgentCli`: models, `list_models`, `quota`, `ask`/`ask_cmd`, `archive_files`, `searchable`, `memory_folder`, `skills_dir`, `get_session_meta`, `get_saved_sessions` | `agentclis/` (`AgentCli` wraps its tool's `Driver`) | `core.driver(tool)` |
| Policy: who may send to whom, read-only sessions, `max_active_sessions`, idle closing, `find_session` by display name | `agentop.ops` (section 6) | checks first, then calls `core.send` / `core.stop` |
| One-shot `ask` (no tmux) | `oneshot.py` | not the core's |
| The terminal WebSocket (`tmux attach-session`) | `service/terminal.py` | `core.attach_argv(id, read_only)` gives the command; typing from it takes `core.typing(id)` |
| Files and Changes: list a folder, find repositories under it, diff | `plugins/viewer`, `plugins/changes` | none: they take a folder and know nothing of sessions or projects (section 5.4) |
| The Memory archive (copies of transcripts the tools delete) | `plugins/memory` | offers its folder with `core.add_transcript_archive(root)`; the core's transcript lookup falls back to it |
| Attention ("waiting for you") | `plugins/attention` | a listener on `core.on("change")` |
| Dialogue, Projects wake, Project Relay, Input bar | plugins | `Agent.send_message`, `Agent.clear`, `Agent.wait`, hooks. No more `PromptPane`, `StopPane`, `CapturePane`, `Actor` in plugins |

### 2.3 Rules that keep it

1. `agentop.core` imports nothing from `agentop` outside `core/` but `paths`, `jsonfile` and `results` (its result and error types). `agentop.projects` imports only `agentop.core`, `paths` and `jsonfile`. `agentop.ops` imports core, projects and the helpers, never a caller (service, CLI, plugins).
2. Nothing outside `core/` imports `agentop.core.*` submodules or runs `tmux`: only names exported by `agentop.core`. A test walks the imports and fails on either (the plugins, service and CLI code listed in 2.1 and 2.2 are today's violators).
3. `agentop.core` knows a session's project only as a name in its record: every session has one (`default` when none is given), and the core lists and prunes by it. What a project is (its folder, its owner, its settings) is `agentop.projects`'.
4. The core stores a session's `readonly` and `counted` flags but doesn't act on them: ops does.
5. The `spec/` suite (lifecycle, send matrix, busy and idle) is the core's acceptance test. It already exercises exactly start, send, read, clear, status and stop through the CLI; each step of the migration keeps it green.

## 3 The interface

```python
from agentop import core
```

### 3.1 Module functions

```python
core.start(spec: StartSpec, *, on_progress: Callable[[str], None] | None = None) -> Agent
core.stop(id: str, *, force: bool = False, detached: bool = False) -> StopResult
core.clear(id: str, *, timeout: float = 30) -> ClearResult
core.send(id: str, text: str) -> None                  # == core.get(id).send_message(text)
core.get(id: str) -> Agent                             # a running session; raises SessionNotFound
core.list(*, project: str | None = None, tool: str | None = None) -> list[Agent]                    # running sessions
core.history_list(*, project: str | None = None, tool: str | None = None) -> list[PastSession]      # ended sessions, newest first
core.history_get(id: str) -> PastSession
core.update(id: str, **fields) -> None                 # running or ended: display_name, description, project
core.status(id: str) -> Status                         # without looking for its process: what the Dialogue Actor polls
core.on(event: str, handler: Callable[[Event], None]) -> Unsubscribe
core.driver(tool: str) -> Driver
core.typing(id: str, *, wait: bool = True, owner_input: bool = False) -> ContextManager   # for code that types by hand (the terminal bridge)
core.current_id() -> str | None                        # the session whose tmux pane this process runs in
core.attach_argv(id: str, *, read_only: bool) -> list[str]
core.add_transcript_archive(root: Path) -> None        # a plugin's copies of transcripts, looked in when the tool's are gone
```

```python
@dataclass(frozen=True)
class StartSpec:
    tool: str                      # "claude" | "codex" | "antigravity"
    work_dir: str                  # where the agent works; the caller chooses it (section 5.4)
    name: str                      # the tmux session name; the caller picks it, the core refuses one taken
    project: str = "default"
    display_name: str = ""
    description: str = ""
    model: str | None = None
    resume: str | None = None      # the tool's conversation id to resume
    extra_dirs: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    readonly: bool = False         # people can only watch it (a dialogue's agents); ops enforces it
    counted: bool = True           # takes a place in max_active_sessions; ops enforces it
```

`start` writes the session's record, launches, and returns once the tool's process is found (today's `launcher.launch`), `NON_IDLE` until the tool is ready for a prompt. On failure it raises `StartFailed`, marks the record failed, and, as now, keeps the tmux session so its screen shows why.

### 3.2 Agent

One running session. A handle: cheap, holds no thread, reads live state on each access.

```python
class Agent:
    id: str                         # stable for its life; today's tmux session name
    project: str
    tool: str
    tmux: str                       # tmux session name
    work_dir: str
    display_name: str; description: str
    readonly: bool; counted: bool
    pid: int | None
    started_at: float | None        # with pid, tells this process from a later one with the same pid

    @property
    def status(self) -> Status: ...
    @property
    def conversation_id(self) -> str | None: ...   # changes on clear

    # send
    def send_message(self, text: str, *, when_idle: bool = False) -> None   # a prompt: bracketed paste, then Enter
    def send_command(self, command: str) -> None     # a slash command: "/clear", "/exit", "/model x"
    def send_keys(self, *keys: str) -> None          # "Enter", "Escape", "C-c", "Up"

    # read
    def screen(self, *, escapes: bool = False) -> str
    def scrollback(self) -> str
    def messages(self, *, since: int = 0) -> list[Message] | None   # None: the tool keeps no transcript we can read
    def last_reply(self) -> str | None                             # from messages(), else from the screen

    # wait
    def wait(self, state: State = State.IDLE, *, after: float | None = None, timeout: float | None = None) -> Status

    # lifecycle
    def clear(self, **kw) -> ClearResult
    def stop(self, **kw) -> StopResult

    # hooks, for this session only
    def on_stop(self, fn) -> Unsubscribe
    def on_clear(self, fn) -> Unsubscribe
    def on_send_message(self, fn) -> Unsubscribe
    def on_change(self, fn) -> Unsubscribe
```

`send_message` queues a prompt sent during a turn, as `agentop send` always has (the tools take it once the turn ends); `when_idle=True` refuses unless the input line is empty and idle. The fully guarded send below is the goal for the pinned-pane callers (Relay), which still use their own: it takes the session's typing lock, leaves copy mode, checks the pane still runs `pid`, and raises `NotReady(reason)` instead of typing into a dialog, an unsent draft, or a running turn. Nothing is half-typed: a failed paste sends no Enter.

### 3.3 Status

Two states. A caller asks one question, "can it take a prompt now?", and gets one answer.

```python
class State(Enum):
    IDLE       # ready for a prompt: its turn has ended, or it has just started and is waiting
    NON_IDLE   # anything else: starting, a turn running, stopped on a permission prompt or question, or not known yet

@dataclass(frozen=True)
class Status:
    state: State
    since: float          # when this state began
    source: str           # "hook" | "screen"
    detail: str = ""      # for people, not for decisions: "starting", "working", "waiting for input", "unknown"
```

How it is decided, per tool, is what `signals.py` and the attention `Watcher` do now: hooks first (Claude, Codex), the screen's busy marker and stillness as fallback (Antigravity, Codex before its first prompt), with the busy-and-idle spec's rule that a still screen showing the busy marker is `NON_IDLE`. Today's states map as: `idle` and `done` → `IDLE`; `working`, `input` and `unknown` → `NON_IDLE`. A session at a permission prompt is `NON_IDLE`: sending to it would answer the prompt, so it must not count as ready. An ended session has no state: it leaves `core.list()` and is in `core.history_list()`.

`agent.wait(IDLE, after=t)` returns at the first `IDLE` whose `since` is at or after `t`, so a caller that sent a prompt at `t` waits for the end of that turn, not an `IDLE` from before it.

### 3.4 Driver (one per tool, in the core)

What differs between tools while one runs, and how each keeps its conversations. `AgentCli` (outside the core) wraps it and adds the rest.

```python
class Driver:
    name: str; binary: str
    start_timeout: float; idle_seconds: float; mouse: bool

    def matches(self, proc_name: str, cmdline: str) -> bool
    def command(self, spec: StartSpec, session_id: str | None) -> str       # launch or resume, with model and dirs
    def hook_flags(self, events_path: Path) -> str                           # "" when the tool has no hooks
    def after_start(self, pane: Pane) -> None                                # accept a trust prompt, ...
    def paste(self, pane: Pane, text: str) -> None                           # how this tool takes a paste
    clear_command: str | None; exit_command: str = "/exit"
    def cleared(self, screen: str) -> bool
    def busy(self, screen: str) -> bool
    def input_problem(self, screen: str) -> str | None                      # why it can't take input now
    def conversation_id(self, pid: int) -> str | None
    def conversation_id_after(self, pid: int, started: float) -> str | None   # from the tool's records once the process is gone
    def transcript_files(self, conversation_id: str, root: Path | None = None) -> list[Path]
    def reader(self, path: Path) -> Reader | None                            # a file as prompts and replies
    def token_usage(self, path: Path) -> dict | None
    def delete_conversation(self, conversation_id: str) -> None
```

### 3.5 History

`core.list()` is the sessions running now; `core.history_list()` the ones that have ended. They are separate calls, not `core.list(closed=True)`, because they return different things: an `Agent` can be sent to and stopped, a `PastSession` can only be read, resumed or deleted.

```python
class PastSession:
    id: str                        # the id it had while it ran
    project: str
    tool: str
    conversation_id: str | None    # the tool's own id; what resume takes
    work_dir: str
    display_name: str; description: str
    title: str | None              # the tool's AI title, as last seen
    started_at: float | None
    ended_at: float
    last_active: float | None      # when the tool last wrote its transcript

    def messages(self) -> list[Message]                 # main conversation, oldest first, across its files (archive fallback)
    def stats(self) -> TranscriptStats                  # prompts, replies, tokens, bytes
    def transcript_files(self) -> list[Path]
    def resume(self, *, name: str, on_progress=None) -> Agent   # core.start with resume=conversation_id, same project and work_dir
    def delete(self) -> None                            # from the tool's store, and the record
```

- **History is what the record file keeps** (3.6): the sessions agentop started that have ended, newest first. A session resumed several times is listed once, by its newest record, and one whose conversation a running session holds is left out.
- **The conversation id is filled in at the end** if the tool only records it then (`conversation_id_after`).
- **Resume makes a new running session**, with a new id and the same conversation, project and work dir; the old record stays history.
- **`agentop history`** lists this history, not every conversation the tools ever saved; that wider list was the only use of `AgentCli.get_saved_sessions`, which stays outside the core in case it is wanted again.

### 3.6 The record file

One file, `~/.agentop/state/sessions.json`, under one lock, holds every session the core knows, running and ended. Each record has the fields today's per-project `sessions.json` records have, and always its project:

```json
{
  "sessions": {
    "Eiger-2953204": {
      "project": "default",
      "tool": "claude",
      "work_dir": "/home/me/code/agentop",
      "tmux_session": "Eiger-2953204",
      "display_name": "Eiger",
      "description": "",
      "model": "opus",
      "pid": 2953310,
      "created_at": 1794027000.1,
      "agent_session_id": "6f0c…",
      "ai_title": "Refactor the core",
      "readonly": false,
      "counted": true,
      "ended_at": null
    }
  }
}
```

- **Retention by count, per project.** Running sessions are always kept. Of the ended ones, the newest 100 are kept for `default` and the newest 50 for every other project; older ones are dropped when a session ends. That replaces the `history_window` time limit. At most a few thousand records, so the file stays small and is read whole.
- `cwd` is renamed `work_dir`. Each project's `.project/sessions.json` is moved in once (`sessions.json.migrated` left behind), the way `state/sessions.json` moved into projects before.
- A write never saves over a file it can't read, as today: an unreadable one is moved aside and the write fails once.

## 4 Hooks

| Event | When | Payload |
|-------|------|---------|
| `start` | the tool's process is up | `agent` |
| `stop` | the process has exited and the tmux session is gone, whoever ended it; its record is now history | `agent`, `StopResult` (or `reason="exited"` when it ended on its own), `past: PastSession` |
| `clear` | `clear` confirmed a new conversation | `agent`, `old_conversation_id`, `new_conversation_id` |
| `send_message` | a prompt, command or keys were submitted | `agent`, `text`, `kind` (`message`/`command`/`keys`) |
| `change` | `status.state` changed (`IDLE` ↔ `NON_IDLE`) | `agent`, `old: Status`, `new: Status` |

- `core.on("change", fn)` hears every session; `agent.on_change(fn)` one. `start` is only global, since there is no `Agent` before it.
- **No `recv_message`.** The app doesn't need one: its terminal is a live `tmux attach-session`, so every update on the screen already streams to it. The only code that wants a reply's text is Dialogue, once a turn ends, and that is `agent.wait(IDLE, after=sent)` then `agent.last_reply()` (`ops.ask`). Everything else that reacts to a turn ending (Projects' wake, Attention) only needs the `change` to `IDLE`. A hook that read the transcript on every turn of every session would cost work nobody uses.
- Hooks are notifications, after the fact, never vetoes. Policy (read-only, limits) is checked by the caller before it calls the core.
- Handlers run on the core's event thread, one at a time per session and in order; an exception is logged and dropped; a slow handler delays only that session's later events.
- Events come from one **monitor**: a thread that ticks the hook files and screens (today's attention `Watcher`). The service runs it, and publishes every event on the core's socket (today's attention feed). `core.on` in another process (the CLI, the dialogue runner) connects to that socket; when the service isn't running, it runs a monitor of its own for just the sessions it watches. Only one monitor per tmux server publishes (a lock under `state/core/`). Events that start in another process (`agentop send`'s `send_message`, a CLI `stop`) are also written to the socket, best effort, so the service's listeners hear them.

## 5 Projects (`agentop.projects`)

A project is a name, a folder, `~/.agentop/projects/<name>/`, and agentop's record of it in that folder's `.project/`. Every session belongs to one; `default` is the Sessions feature's. The folder is a place to keep things: the project's record, plugin data, and the work dirs of sessions that are given one inside it. A project doesn't decide where its sessions work; whoever starts a session does (5.4).

### 5.1 Module functions

```python
from agentop import projects

projects.root_dir() -> Path                                   # ~/.agentop/projects (AGENTOP_HOME moves it)
projects.list(*, owner: str | None = None, closed: bool = False) -> list[Project]
projects.get(name: str) -> Project                            # raises ProjectNotFound
projects.find(name: str) -> Project | None
projects.create(name: str, *, owner: str, welcome: str = "", instructions: str = "",
                settings: dict | None = None, fresh: bool = False) -> Project
projects.close(name: str) -> None                             # drops the record, keeps the folder; refuses while sessions run
projects.default() -> Project                                 # made on first use
projects.split_target("other/dev") -> ("other", "dev")
projects.is_valid_name(name: str) -> bool
```

`projects.close` refuses while the project has running sessions; stopping them first is `ops.close_project` (section 6).

### 5.2 Project

```python
class Project:
    name: str
    owner: str                     # who made it: "core" (default), "projects", "project-relay", "dialogue", ...
    created_at: float
    welcome: str; instructions: str
    settings: Mapping[str, Any]

    def dir(self) -> Path                      # ~/.agentop/projects/<name>/
    def data_dir(self, plugin_id: str) -> Path # dir()/.project/<plugin_id>/, a plugin's own files for this project

    # sessions
    def sessions(self) -> list[core.Agent]             # core.list(project=name)
    def history(self) -> list[core.PastSession]        # core.history_list(project=name)
    def get_session(self, name_or_id: str) -> core.Agent   # display name, tmux name, or id; raises SessionNotFound / Ambiguous
    def start_session(self, spec: core.StartSpec, *, on_progress=None) -> core.Agent   # a free tmux name in the project, then core.start
    def move_session(self, id: str, to: Project) -> None   # core.update(id, project=to.name)

    # record
    def update(self, *, welcome=None, instructions=None, settings=None) -> None
    def layout(self) -> dict | None; def set_layout(self, layout: dict) -> None   # the app's saved tabs

    def on_session_start(self, fn); def on_session_stop(self, fn)   # core hooks filtered to this project's sessions
```

### 5.3 What moves

| Today | In `agentop.projects` |
|-------|-----------------------|
| `projects.py` functions returning dicts (`get`, `list_projects`, `list_closed`, `create`, `adopt`, `fill_in`, `close`, `ensure_default`, `folder`, `meta_dir`, `read_layout`, `write_layout`) | `Project` objects and the functions in 5.1 |
| `.project/sessions.json` in each project | gone: the core's one record file (3.6) |
| Plugins writing `projects.meta_dir(name) / "tasks.json"`, `relay.json`, ... | `project.data_dir(plugin_id)`, moved once on upgrade |
| `projects.has_coordinator`, `coordinator.py` | not the core's: the Projects plugin's (and Relay's) |

### 5.4 Work dirs, and Files and Changes

A session's **work dir** is where its agent works, and the only folder Files and Changes show for it. The code that starts the session chooses it:

| Who starts it | Its work dir |
|---------------|--------------|
| Project Relay's Paxton and Fox, a Projects Coordinator | the project's folder, `project.dir()`: Files and Changes then show everything in the project |
| A session from the Sessions feature (`default`), such as `agentop-dev` | the folder it was started in, often a repository |
| A dialogue's agents | the dialogue project's folder |

Files and Changes take a folder and nothing else. They don't know sessions or projects:

```python
# plugins/changes
def changes(root: Path) -> dict: ...                       # repositories under root, their uncommitted changes
# plugins/viewer
def list_dir(root: Path, relative: str) -> dict: ...
def read_file(root: Path, relative: str) -> dict: ...
def diff(root: Path, relative: str, repo: str, stage=None) -> dict: ...
```

The folder comes from the service, never from the client, since a route that took any path would read any file. A plugin route asks for a session's work dir with `api.work_dir_route`, and the service resolves `?session=<id>` (running or ended) to its `work_dir` before calling it:

```python
@api.work_dir_route("/changes")
async def list_changes(root: Path):
    return await asyncio.to_thread(repos.changes, root)
```

When a work dir is a project's folder, the service also hides `.project/` inside it, as the viewer does today. Neither plugin reads `SessionStore` rows, `projects`, or `paths` any more.

## 6 Ops (`agentop.ops`)

A collection of convenient operations. Each is a short series of `agentop.core` and `agentop.projects` calls, plus the policy every caller should apply the same way. Ops keep no state, block until done, and raise `OpsError` (with `matches` when a name meant several sessions). The CLI calls them in its own process, and the service calls them from its routes, so `agentop send` and `POST /send` do the same thing; a plugin may use them or go to the core and projects directly.

### 6.1 Sessions

| Op | Made of |
|----|---------|
| `ops.list_sessions(project=None)` | `core.list(project=...)` |
| `ops.find_session(target, project=None) -> Agent` | `projects.split_target` → `project.get_session(name)`; else a tmux name in any project, with or without its `-<suffix>` |
| `ops.start(tool, work_dir, *, project="default", name="", model=None, prompt=None, readonly=False, counted=True, on_progress=None)` | check `max_active_sessions` (`ops.make_room` if it should) → `project.start_session(StartSpec(...))` → if `prompt`: `agent.wait(IDLE)` → `agent.send_message(prompt)` |
| `ops.start_from_prompt(prompt, *, project="default")` | `starting.probe` (tool, model, work dir, name) → `ops.start(..., prompt=prompt)` |
| `ops.stop(target, project=None)` | `find_session` → `core.stop(id)` (`detached=True` when it is `core.current_id()`) |
| `ops.send(target, text, *, sender=None, header=True)` | `find_session` → not read-only → add `[agentop send from <sender>]` → `core.send(id, text)` |
| `ops.clear(target)` | `find_session` → not read-only → `core.clear(id)` |
| `ops.clear_and_send(target, text)` | `ops.clear` → `agent.wait(IDLE)` → `agent.send_message(text)` (Relay's hand-over to Fox) |
| `ops.ask(target, text, *, timeout)` -> `str \| None` | `ops.send` → `agent.wait(IDLE, after=sent)` → `agent.last_reply()` (a dialogue turn; `agentop send --wait`) |
| `ops.wait(target, *, timeout)` | `find_session` → `agent.wait(IDLE)` |
| `ops.rename(target, display_name=None, description=None)` | `find_session` → `core.update(id, ...)` |
| `ops.close_idle(hours)` | `core.list()` → `IDLE` for longer than `hours` by `status.since` → `core.stop` each |
| `ops.make_room()` | the counted session `IDLE` longest → `core.stop` |
| `ops.current_session()` | `core.current_id()` → `core.get(id)` |

### 6.2 History

| Op | Made of |
|----|---------|
| `ops.history(project=None)` | `core.history_list(project=...)` (`agentop history`, `GET /history`) |
| `ops.resume(history_id)` | `core.history_get(id)` → check `max_active_sessions` → a free name in its project → `past.resume(name=...)` |
| `ops.delete_history(history_id)` | `core.history_get(id).delete()` |

### 6.3 Projects

| Op | Made of |
|----|---------|
| `ops.create_project(name, *, owner, welcome="", instructions="", tool=None)` | `projects.create(...)`; with `tool`, the owner's first session through `ops.start(tool, project.dir(), project=name)` |
| `ops.close_project(name)` | `project.sessions()` → `core.stop` each → `projects.close(name)` |
| `ops.move_session(target, to_project)` | `find_session` → `project.move_session(id, projects.get(to_project))` |

### 6.4 Today's `ops.py` against this

| Today | After |
|-------|-------|
| `get_sessions(with_meta)` | `list_sessions` (token usage and titles stay the store's slow tick) |
| `current_session()` | `current_session()` |
| `accepts_prompts(row)`, `is_valid_short_name()` | inside `send` and `clear`; `projects.is_valid_name` |
| `start(...)`, `_place`, `_launch_params`, `_record_start` | `start`; naming in `project.start_session`, the record in `core.start` |
| `first_prompt(...)` | `start(..., prompt=...)` |
| `resume_session(...)` | `resume` (from a `PastSession`) |
| `stop(..., pane=, agent_alive=, guard=)` | `stop`; the pinned-pane checks are the core's default |
| `stop_detached`, `_stop_now` | `stop` (`core.stop(detached=True)`) |
| `find_session`, `_bare` | `find_session` |
| `send(...)` | `send` |
| `clear(...)` (`spec` branch) | `clear` |
| `get_saved_sessions`, `delete_saved_session` | `history`, `delete_history` |
| `SessionStore.close_idle`, `make_room`, `starting.idle_to_close`, `room_to_make` | `close_idle`, `make_room` |

## 7 What changes for today's callers

| Now | After |
|-----|-------|
| `ops.start` → `AgentCli.start_session` → `launcher.launch` | `ops.start` → `project.start_session` (name) → `core.start` (record, launch) |
| `ops.stop` builds an `AgentInstance` | `core.stop(id)`; `ops.stop_detached` → `core.stop(id, detached=True)` |
| `ops.send` → `agent.deliver` | policy, then `core.send` |
| `agentop send` → the CLI's `deliver()`, through the service when it runs | `ops.send` in the CLI's own process (8.2) |
| Dialogue `Actor.send` / `receive` over the feed socket | `ops.ask`: `agent.send_message`, `agent.wait(IDLE, after=sent)`, `agent.last_reply()` |
| Projects `wake.Pane`, `fetch` of the feed, waiting on `done` | `agent.status`, `agent.on_change` to `IDLE`, `agent.send_message` |
| Project Relay `PromptPane`, `StopPane`, its own typing lock | `agent.clear()`, `agent.stop()`, `agent.send_message()`; the pinned-pane checks are the core's default |
| Input bar `Session.send_keys`, `CapturePane` | the service's `/send` and key routes → `ops.send`, `agent.send_keys`, `agent.screen()` |
| `SessionStore` rows' busy and waiting from the attention plugin | `agent.status`; attention keeps only "needs you" |
| `SessionStore` listing unmanaged agents from `scanner.py` | gone |
| `PluginAPI.status_feed` | `core.on` |
| Changes and the File viewer reading store rows' `cwd`, `projects.folder(name)` | a `root` from `api.work_dir_route` (5.4) |
| Plugins writing under `projects.meta_dir(name)` | `projects.get(name).data_dir(plugin_id)` |

## 8 How the other parts use it

### 8.1 Ground rules for every caller

- The core is a **synchronous, thread-safe library**: every call blocks until it is done (`start` until the process is found, `stop` until it has exited, `clear` until the new conversation shows). The service calls it with `asyncio.to_thread`; the CLI and runners call it directly.
- Hooks run on the core's event thread. An asyncio caller hands them to its loop with `loop.call_soon_threadsafe`; it never does slow work in the handler itself.
- Errors are typed: `SessionNotFound`, `StartFailed`, `NotReady(reason)` (dialog open, draft in the input line, not idle), `PasteError`, `ClearFailed`. Each caller turns them into its own form: an exit status and a message (CLI), an HTTP status (API), an error frame (WebSocket).
- **Policy is checked before the core is called, by the caller**: read-only, over `max_active_sessions`, who may send to whom. The core only refuses what is unsafe for the terminal.
- Callers address sessions by id. Turning what a person typed (`deploy`, `other/dev`, a display name) into an id is `ops.find_session`'s job.

### 8.2 The CLI

The CLI never goes through the service. Its commands call ops (or the core) in its own process, with or without the service running; the core's locks (typing, the record file, one monitor per tmux server) are files under `state/`, shared by every process. This matters most for `agentop send`: agents run it from their own sessions (the `handoff` skill), and it must work whether or not the service is up.

```python
# agentop send deploy "run the tests"          (from an agent's session, by the handoff skill)
agent = ops.send(args.target, text, project=own_project, sender=ops.current_session())
print(f"Sent to {agent.display_name or agent.id}.")             # OpsError → message, exit 1

# agentop stop deploy        (from inside itself, ops.stop detaches)
ops.stop(args.target, project=own_project)

# agentop clear deploy
ops.clear(args.target)                                          # "deploy isn't idle" → exit 1

# agentop start --tool codex --cwd . --name deploy
agent = ops.start("codex", os.getcwd(), project=own_project, name="deploy", prompt=args.prompt)

# agentop list / agentop history
ops.list_sessions(); ops.history()

# agentop project create | close | show | list
ops.create_project(name, owner="core"); ops.close_project(name)
projects.get(name).sessions(); projects.list()
```

New commands the core makes cheap, if wanted:

```bash
agentop status deploy            # IDLE since 12:03 (hook)
agentop wait deploy              # blocks until it is idle; exit 1 on timeout
agentop read deploy --last       # the last reply, from the transcript or the screen
```

`wait` uses `agent.wait(IDLE, after=...)`: events from the service's socket when the service runs, else a monitor in the CLI process for that one session.

### 8.3 The API service (`/api/v2`)

`SessionStore` stops building session state from a scan diff and becomes a view of `core.list()` and `core.history_list()`, with each agent's `status`. Its background tick keeps only the slow work: token usage and titles (`with_meta`), and idle closing (`ops.close_idle`).

The app's input bar goes through the service: the browser calls `POST /send`, and the route calls `ops.send`, the same op `agentop send` runs. The terminal's own keystrokes go through the terminal WebSocket (8.5).

| Route | Today | With the core |
|-------|-------|---------------|
| `GET /sessions`, `GET /sessions/{id}` | store rows from scans | `ops.list_sessions()`, `core.get(id)`; `status` is `agent.status` |
| `POST /sessions`, `POST /start/launch` | `ops.start` → `AgentCli.start_session` | `to_thread(ops.start, ..., on_progress=store.set_step)`; 202 as now |
| `POST /sessions/{id}/stop`, `DELETE /sessions/{id}` | `ops.stop` → `AgentInstance` | `to_thread(ops.stop, id)`; the record becomes history |
| `POST /send` (input bar, other sessions) | `ops.send` → `agent.deliver` | `to_thread(ops.send, ...)`; `NotReady` → 409 with the reason |
| Input bar keys (Escape, Enter, arrows) | `Session.send_keys` in the input plugin | `agent.send_keys(...)` |
| `POST /sessions/{id}/clear` (new) | none (`ops.clear` is CLI-only on `spec`) | `to_thread(ops.clear, id)`; 409 when not idle |
| `GET /sessions/{id}/messages` (new, optional) | the File viewer reads the transcript file | `agent.messages(since=n)` |
| `/files`, `/changes` (plugins) | from the store row's `cwd` | `api.work_dir_route`: the session's `work_dir` (5.4) |
| `/memory`, `/transcripts` | `AgentCli`, `transcripts.py` | `AgentCli.memory_folder`; `agent`/`past.transcript_files()` |
| `GET /history` | `history.past_sessions` over the store's rows | `ops.history(project)` |
| `GET /history/{id}/stats`, `/conversation` | `transcripts.transcript_stats`, `read_conversation` | `core.history_get(id).stats()`, `.messages()` |
| `POST /history/{id}/resume` | `ops.resume_session` | `to_thread(ops.resume, id)` |
| `DELETE /history/{id}` | `ops.delete_saved_session` | `ops.delete_history(id)` |
| `/start/probe`, `/start/models` | `starting.py`, `cli_models.py` | unchanged: not the core's |

Plugins keep their `PluginAPI`. `api.status_feed` is replaced by `api.core`, the same module, so a plugin writes `api.core.on("change", ...)` and can be given a fake core in tests.

### 8.4 The events WebSocket (`/ws/events`)

The store registers once at startup and turns core events into the frames the app already reads, so the UI changes little:

```python
for name in ("start", "stop", "clear", "change", "send_message"):
    core.on(name, lambda event: loop.call_soon_threadsafe(store.on_core_event, event))
```

| Core event | Frame on `/ws/events` | Plugin listener event (`api.on`) |
|------------|----------------------|----------------------------------|
| `start` | `session.upserted` (`NON_IDLE`, "starting") | `session.started` |
| `change` | `session.upserted`, with `status: {state, since, source, detail}` | `session.status` (new) |
| `send_message` | none (the sender already knows) | `session.sent` (new): Memory and Projects can log prompts without reading the terminal |
| `clear` | `session.upserted` (new `conversation_id`) | `session.cleared` (new) |
| `stop` | `session.removed`, and History's list changes | `session.exited` |

Status no longer waits for a scan tick, so idle and non-idle reach the app as soon as the monitor sees them. The `scan` listener event stays for plugins that want the whole list, sent from the store's tick.

### 8.5 The terminal WebSocket (`/ws/sessions/{id}/terminal`)

The terminal stays a PTY running `tmux attach-session`, bridged in `service/terminal.py`. It streams everything the agent draws, as it draws it. It is the one caller that types raw bytes, so it uses the two low-level exports and nothing else:

```python
argv = core.attach_argv(id, read_only=read_only)               # the tmux command, exact target, private socket
...
async def on_input(data: bytes):
    with core.typing(id, wait=False, owner_input=True):        # TypingBusy → drop the frame, as now
        os.write(pty_fd, data)
```

- `core.typing(id)` is the same lock `send_message`, `clear` and `stop` take, so a person's keystrokes never interleave with a prompt agentop is pasting; `owner_input=True` records that a person typed, which the core's checks (and Projects' wake) read before typing for anyone else.
- Whether this attach is read-only (a dialogue's agent, `?readonly=true`) is decided by the service from `agent.readonly` before it calls `attach_argv`; the core just builds the flags.
- The size frame for read-only attaches, the browser-client registration and `client-result` frames stay in the service.

### 8.6 Plugins

```python
# Dialogue: one turn (replaces Actor.send / Actor.receive)
reply = ops.ask(agent.id, prompt, timeout=1800)

# Projects wake: nudge the Coordinator when it goes idle with nothing typed
def on_change(event):
    if event.new.state is State.IDLE and not pursuit.done(project):
        try:
            event.agent.send_message(pursuit.wake_note(project) + text)
        except core.NotReady:
            pass                                             # a draft or a dialog: try on the next change
coordinator.on_change(on_change)

# Project Relay: start Fox in the project's folder; clear it between tasks
fox = project.start_session(StartSpec("codex", str(project.dir()), name=..., project=project.name))
fox.clear()                                                  # ClearFailed / NotReady → record and retry later

# Attention: "needs you" is an IDLE nobody has looked at since it went idle
api.core.on("change", lambda e: attention.mark(e.agent.id, e.new))

# Changes: a folder in, its repositories' changes out
@api.work_dir_route("/changes")
async def list_changes(root: Path): ...
```

### 8.7 Who runs what

| Process | Calls the core for | Gets events from |
|---------|--------------------|------------------|
| `agentop serve` | everything; it runs the monitor | the monitor, in-process; publishes them on the core's socket |
| `agentop` CLI | start, stop, send, clear, list, history, read | the socket when the service runs; else its own monitor, only while `wait` runs |
| Dialogue runner (`python -m ...dialogue.runner`) | send, wait, read, stop | the socket; its own monitor for its sessions when the service is down, so a dialogue survives a restart as today |
| Tests, `spec/` | the public API | a monitor started by the test, on the private tmux socket |

## 9 Decisions

| Question | Decision |
|----------|----------|
| Agents the core didn't start | Ignored: not listed, not watched |
| Status states | Two: `IDLE` and `NON_IDLE`. Starting, working, a permission prompt and unknown are all `NON_IDLE`; `detail` says which, for people only |
| Session records | One file, `state/sessions.json`, every record with its project; ended sessions kept per project: the newest 100 in `default`, 50 in others |
| `recv_message` | Dropped (section 4): the terminal streams the screen, and the one caller that wants a reply's text asks for it after the turn ends |
| `agentop send` | Calls `ops.send` in its own process, never through the service. The input bar calls the service's `/send`, which calls the same `ops.send` |
| Work dir | A session's, chosen by whoever starts it. Files and Changes take a folder; the service gives them the session's work dir |

## 10 Migration, in steps that each keep `spec/` and `tests/` green

1. Create `agentop/core/` with the public API as a facade over today's modules; add the import-rule test, with today's violators allow-listed.
2. Move `tmux.py`, `launcher.py`, `agent_instance.py`, `actor.py`, `signals.py`, `signal_hook.py` in; split `Driver` out of `AgentCli`.
3. Move the attention `Watcher` and the feed socket into `core/status` and `core/events`, with the two states; attention becomes a `core.on("change")` listener.
4. Move the records, history and transcripts into the core: the per-project `sessions.json` files into `state/sessions.json` with count retention (`core/records.py`), `history.py` and `transcripts.py` into `core/history.py` and `core/transcripts.py`; `core.history_list`, `PastSession`. The History API and `agentop history` move onto them. Drop the unmanaged-agent scan.
5. Turn `projects.py` into `agentop.projects` (`Project`, `dir()`, `data_dir()`, `sessions()`, `history()`, `start_session`), with the old dict functions kept as wrappers until their callers are gone.
6. Rewrite `ops.py` as section 6; `agentop send` calls `ops.send` directly; the CLI and the API routes call ops only.
7. Give Files and Changes a folder (`api.work_dir_route`), and port the other plugins one at a time (Input bar, Dialogue, Projects wake, Project Relay), removing each from the allow-list. Done when the list is empty.

## 11 Where the migration stands

Done on the `core-refactor` branch, a commit each, `tests/` at its baseline after every one:

| Step | What was done |
|------|---------------|
| 2 | `tmux`, `launch`, `control`, `hooks`, `signal_hook`, `feed`, `conversation`, `transcripts`, `history`, `records` are in `agentop/core/`; each tool's `Driver` is in `core/drivers/`, and its `AgentCli` subclasses it. `agentop/signal_hook.py` stays as a forwarder, since running sessions' hook settings name it |
| 3 | The `Watcher` is `core/monitor.py`, the socket `core/feed.py`; the service's store runs them and emits `change`. A status is `idle` or `non_idle`, with `detail` |
| 4 | `state/sessions.json` with count retention and `work_dir`; each project's file moves in once. `core/live.py` lists only agentop's tmux sessions, so `scanner.py` is gone. `agentop history` reads `core.history_list` |
| 1 | `agentop.core` exports the interface of section 3 (`core/api.py`, `core/events.py`); `tests/test_boundaries.py` holds rule 1 and rule 2, with the files still reaching into the core listed |
| 5 | `Project`, a `dict` subclass, so `projects.get` and the rest return it and their callers are unchanged |
| 6, partly | `ops.send`, `ops.clear`, `ops.ask`, `ops.wait`, `ops.clear_and_send` go through `core.Agent`; `agentop send`, Projects' wakes and Relay call `ops.send` directly; `POST /sessions/{id}/clear` |
| 7, partly | `api.work_dir_route` and `api.inside`; Changes and the diff view take a folder. The Dialogue's `Actor` is the plugin's, on `core.status` |

Where it differs from the sections above:

- **Module names.** `core/api.py` (not `core/agent.py`), and the status code is `core/hooks.py`, `core/monitor.py`, `core/feed.py`, not a `core/status/` folder. `core/live.py` is new: the listing that replaced the scanner.
- **`projects.get` returns `None`** for a missing project, as `find` does, rather than raising: some fifty callers check for `None`. A `Project` is the project's record as a `dict`, so `project.update` stays `dict.update`; changing the record is `project.save(welcome=, instructions=, settings=)`.
- **`stop` events** come from the service, when a running session leaves its list, not from `Agent.stop` in whichever process called it.
- **Events stay in the process** that emits them: a handler in the CLI hears only the CLI's own. The service's `change` reaches other processes only as the status on the feed socket.
- **The app's History** (`GET /history`) still applies `history_window`; the records are pruned by count, and `agentop history` lists them all.

Left to do:

- Port the files in `STILL_REACHING_IN` (`tests/test_boundaries.py`) onto `agentop.core`: the CLI, the service's store, terminal and routes, `starting.py`, the Input bar, Projects (wake, checker, CLI) and Project Relay (boundary, workers, recovery, migration). Relay's pinned-pane typing and stopping is the largest; it should become the guarded `Agent.send_message` and `Agent.stop` of 3.2.
- The rest of section 6: `ops.start` and `ops.resume` on `project.start_session` / `PastSession.resume`, `ops.stop` on `core.stop`, `close_idle` and `make_room` out of the store.
- Session rows and the API still call a session's folder `cwd`; renaming it `work_dir` reaches the UI and the API schema.
- Run `spec/` against real Claude Code and Codex: `tests/` runs a fake agent.

