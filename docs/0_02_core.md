# Core: sessions, agents in tmux, and projects

Status: **in progress** on the `core-refactor` branch (section 11). The boundary and the interface to refactor toward.

## 1 What the core is

A **session** is one agent CLI's chat process (Claude Code, Codex, Antigravity) living in a tmux session that agentop started. A **project** is a named group of sessions and the folder they share. `agentop.core` is both:

```python
from agentop.core import Sessions, Projects

session = Sessions.start("claude", "/home/me/code/app", project="default", display_name="dev")
session.send("run the tests")
session.wait()                                  # until it is IDLE again
print(session.read())                           # its screen
Sessions.send_to(other.id, "the tests pass", sender=session)   # a prompt to a session, saying who it is from
session.info; session.state                     # what it is (id, project, tool, dir, ...); IDLE or NON_IDLE
session.clear(); session.stop()

project = Projects.create("app", owner="core")
project.info; project.state; project.dir         # what it is; OPEN or CLOSED
project.sessions; project.past_sessions
past = project.get_past_session("dev-1234"); past.resume(); past.delete()
project.close()
```

The core is the only code that touches an agent's process or its tmux session, and keeps the one record of every session agentop started, running or ended. A session does seven things:

| Verb | What it means |
|------|---------------|
| start | `Sessions.start`: create the tmux session, launch the tool in it with the hook flags, wait until the tool's process is there |
| stop | `session.stop()`: interrupt, `/exit`, wait, then kill the tmux session |
| clear | `session.clear()`: submit the tool's clear command when the agent is idle with an empty input line, and confirm the new conversation |
| send | `session.send(prompt)`, `Sessions.send_to(session_id, prompt, sender=)`, `send_command`, `send_keys`: type into an agent, safely |
| read | `session.read()`: the screen or the scrollback; `messages()` and `last_reply()`: the conversation, when the tool records one |
| state | `session.state`: `SessionState.IDLE` or `NON_IDLE`, from the tool's hooks when it has them, else from the screen |
| history | `project.past_sessions`, `PastSession`: the record of each session after it ends; read it, resume it, delete it |

and it tells whoever listens when any of those happen (section 4).

Above the core is **`agentop.ops`** (section 6): convenient operations for the rest of agentop, each a series of core calls plus the policy every caller applies the same way. Everything else is built from those two: the start probe and model routing, the Memory archive, the service and its API, the CLI, and every plugin.

The core drives only the agents it started. Agents run by hand, in a terminal agentop didn't open, are out of scope: not listed, not watched.

### 1.1 Layers

```
 callers      cli.py · service/ (API, WebSockets, SessionStream) · plugins (changes, viewer, dialogue, relay, input, attention, memory, ...)
   │            call ops and the core; plugins also get the service's PluginAPI (routes, store, events)
 ops          agentop.ops: convenient operations, each a series of core calls; no state of its own
   │
 core         agentop.core: Sessions and Projects, the objects Session, PastSession and Project, and the data in core/models.py
   │            core/tmux.py runs every tmux command; core/harness.py is the Harness interface and its defaults
 harnesses    agentop.harnesses: one Harness per agent CLI (claude.py, codex.py, antigravity.py), registered with the core
```

Helpers beside ops that aren't about running agents (`files.py`) stay where they are and are called by ops or the callers. Each tool's harness is one object, which the core and the rest of agentop share: `harnesses/base.py`'s `Harness` extends the core's with what the core doesn't need (models, quota, one-shot prompts, the Memory archive).

### 1.2 Modules

| Module | What it holds |
|--------|---------------|
| `core/models.py` | Plain data, importing nothing from the core: `SessionInfo`, `ProjectInfo`, `SessionState`, `ProjectState`, `StateInfo`, `SessionStatus`, `ClearResult`, and the errors `SessionNotFound`, `ProjectNotFound`, `NotReady`, `ProjectError` |
| `core/session.py` | `Session`, and how one starts, is listed, changed and stopped (Ctrl-C, `/exit`, then its tmux session) |
| `core/past_session.py` | `PastSession`, and the list of ended sessions |
| `core/project.py` | `Project` |
| `core/sessions.py` | `Sessions`: start, list, get, send_to, the ended ones, states, hooks |
| `core/projects.py` | `Projects`: list, get, create |
| `core/project_records.py` | Each project's record on disk, as dicts |
| `core/tmux.py` | Every tmux operation: sessions, panes, pasting, capturing, attaching, the private socket |
| `core/harness.py` | `Harness`: the interface each agent CLI implements, with the default behaviour, the typing lock, and the registry of harnesses |
| `core/status/` | A session's status: `hooks.py` (the tools' hooks; the hook itself is `agentop/cli_hook.py`), `monitor.py` (hooks and screens into idle or non_idle), `feed.py` (publishes it, and its socket) |
| `core/launch.py`, `events.py`, `records.py`, `history.py`, `transcripts.py`, `conversation.py`, `tracker.py` | The parts the objects are built from; private to the core |
| `agentop/harnesses/` | `ClaudeHarness`, `CodexHarness`, `AntigravityHarness`: each CLI's implementation of `Harness` |

## 2 The boundary

### 2.1 Rules that keep it

1. `agentop.core` imports nothing from `agentop` outside `core/` but `paths` and `jsonfile`; its result and error types are its own, in `core/models.py`. `agentop.harnesses` imports the core and helpers, never ops or a caller. `agentop.ops` imports the core and the helpers, never a caller (service, CLI, plugins).
2. Nothing outside `core/` imports `agentop.core.*` submodules or runs `tmux`: only names exported by `agentop.core`. `harnesses/` may also use `core.harness`, `core.tmux`, `core.conversation` and `core.transcripts`, since it implements the Harness. `tests/unit/agentop/test_boundaries.py` walks the imports and fails on anything else; the files that still reach in are listed there, and the list only shrinks.

   The dependency tests read every import with one scanner (`tests/support/imports.py`): at the top or inside functions and blocks, absolute or relative, by `import_module` and the like with a literal name, and under `if TYPE_CHECKING:` too, since that is a dependency of the design all the same. A load by a computed name fails in the core, the harnesses, `ops.py` and Relay unless it is listed as reviewed. It does not see attribute access on an imported package (`agentop.core.records` after `import agentop.core`), code in a string, or a path through a module outside the set being checked. `test_dependency_checks.py` shows each check failing on a small source tree.
3. The core knows a tool only through its registered `Harness`. `agentop.harnesses` registers the shipped ones when it is imported.
4. The core stores a session's `readonly` and `counted` flags but acts on them only in `Sessions.send_to` (nothing is sent to a read-only one): the rest of the policy is ops'.
5. Inside the core, imports go one way, each at the top of its file: `models.py` (plain data) is imported by everything and imports nothing of the core; `tmux`, `records`, `project_records`, `status/`, `harness` and the other parts sit above it; then `session.py`, `past_session.py`, `project.py`; then `sessions.py` and `projects.py`.

### 2.2 What stays outside

| Stays | Where | Talks to the core by |
|-------|-------|----------------------|
| The rest of `Harness`: models, `list_models`, `quota`, `ask`/`ask_cmd`, `archive_files`, `searchable`, `memory_folder`, `skills_dir`, `get_session_meta`, `get_saved_sessions` | `harnesses/` (its `Harness` extends the core's) | `Sessions.harness(tool)` |
| Policy: who may send to whom, read-only sessions, `max_active_sessions`, idle closing, finding a session by what a person typed | `agentop.ops` (section 6) | checks first, then calls the core |
| One-shot `ask` (no tmux) | `harnesses/oneshot.py` | not the core's |
| The terminal WebSocket (`tmux attach-session`) | `service/terminal.py`, `service/v3/core/terminal.py` | `Sessions.attach_argv(id, read_only=)` gives the command; typing from it takes `Sessions.typing(id)` (`TypingBusy` when held); `in_tmux`, `window_size`, `refresh_client` and `browser_client_file` the rest. v3's uses only these; v2's still reaches into `core.tmux` |
| Files and Changes: list a folder, find repositories under it, diff | `plugins/viewer`, `plugins/changes` | none: they take a folder and know nothing of sessions or projects (section 5.3) |
| The Memory archive (copies of transcripts the tools delete) | `plugins/memory` | `Sessions.add_transcript_archive(roots)`; the core's transcript lookup falls back to it |
| Attention ("waiting for you") | `plugins/attention` | a listener on `Sessions.on("change")` |
| Dialogue, Relay, Input bar | plugins | `Session.send`, `Session.clear`, `Session.wait`, hooks |

## 3 Sessions

```python
from agentop.core import Sessions, Session, PastSession, SessionState
```

### 3.1 `Sessions`

```python
Sessions.start(tool, work_dir, *, project="default", name="", display_name="", description="", model=None,
               resume=None, extra_dirs=(), params=None, readonly=False, counted=True, on_progress=None) -> Session
Sessions.list(*, project=None, tool=None) -> list[Session]          # running now
Sessions.get(id) -> Session                                          # raises SessionNotFound
Sessions.send_to(id, prompt, *, sender=None, when_idle=False) -> Session   # sender: a Session or a label; refuses a read-only one
Sessions.list_past(*, project=None, tool=None) -> list[PastSession]  # ended, newest first
Sessions.get_past(id) -> PastSession
Sessions.current() -> Session | None                                 # the session this process runs in
Sessions.current_id() -> str | None                                  # the same, without looking for its process
Sessions.update(id, **fields)                                        # running or ended: display_name, description, project
Sessions.stop(id, **kw) -> StopResult                                # also ends one whose agent already exited
Sessions.state_info(id) -> StateInfo                                 # without looking for its process: what the Dialogue polls
Sessions.on(event, handler) -> Unsubscribe
Sessions.harness(tool) -> Harness
Sessions.typing(id, *, wait=True, owner_input=False) -> ContextManager   # for code that types by hand (the terminal bridge)
Sessions.attach_argv(id, *, read_only) -> list[str]
Sessions.in_tmux(id) -> bool                                         # its tmux session is there now, before any scan sees it
Sessions.window_size(id) -> (cols, rows) | None
Sessions.refresh_client(client_tty)                                  # redraw a terminal's attached tmux client
Sessions.browser_client_file(pid) -> Path                            # where a browser terminal's tmux client says which session it types into
Sessions.tmux_version() -> str | None
Sessions.tmux_server_pid() -> int | None
Sessions.add_transcript_archive(roots)                                # a plugin's copies of transcripts
```

`start` writes the session's record, launches, and returns once the tool's process is found, `NON_IDLE` until the tool is ready for a prompt. Without `name`, the harness makes a free tmux name from `display_name`; a taken name, or a project that doesn't exist, is refused before anything is written. On failure it raises `StartFailed` (`reason`, `confirmed`, `why`, `evidence`; [0_04_sessions.md 6](0_04_sessions.md#6-starting-a-session)), marks the record failed with that `failure`, and keeps the tmux session so its screen shows why. `settle_start(id)` settles a start whose starter has gone, `adopt(id)` makes a session whose agent appeared after an uncertain start `running`, and `withdraw_start(id)`, `start_pending(id)` and `pane_busy(id)` let a plugin check that nothing of an earlier launch can still start before it retries.

### 3.2 `Session`

One running session. A handle: cheap, holds no thread, reads live state on each access.

```python
class Session:
    id: str                         # stable for its life; its tmux session name
    project: str; tool: str; tmux: str; work_dir: str
    display_name: str; description: str
    readonly: bool; counted: bool
    pid: int | None
    started_at: float | None        # with pid, tells this process from a later one with the same pid
    label: str                      # "project/display_name": how a message from it names it

    info: SessionInfo               # what stays the same while it runs: the fields above, its model, conversation id
    state: SessionState             # IDLE or NON_IDLE
    state_info: StateInfo           # the state, since when, from where, and a detail for people
    conversation_id: str | None     # changes on clear

    # send
    def send(self, prompt, *, sender=None, when_idle=False) -> None    # bracketed paste, then Enter
    def send_command(self, command) -> None                            # "/clear", "/exit", "/model x"
    def send_keys(self, *keys) -> None                                 # "Enter", "Escape", "C-c", "Up"

    # read
    def read(self, *, scrollback=False, escapes=False) -> str
    def messages(self, *, since=0) -> list[Message] | None             # None: the tool keeps no transcript we can read
    def last_reply(self) -> str | None                                 # from messages(), else the screen

    def wait(self, state=SessionState.IDLE, *, after=None, timeout=None, stop=None) -> StateInfo | None  # None once stop() is true
    def clear(self) -> ClearResult
    def quit(self) -> StopResult                                       # the agent only; its tmux session stays at the shell
    def stop(self, **kw) -> StopResult                                 # quit, then kill the tmux session

    # hooks, for this session only
    def on_stop(fn); def on_clear(fn); def on_send(fn); def on_change(fn)
```

`send` queues a prompt sent during a turn, as `agentop send` always has (the tools take it once the turn ends); `when_idle=True` refuses unless the input line is empty and idle. With `sender`, the prompt starts `[agentop send from <sender>]`. `Sessions.send_to` finds the session by id, refuses a read-only one, and sends with the sender's `label` (`project/display_name`). A failed paste sends no Enter and raises `NotReady`.

### 3.3 State

```python
class SessionState(str, Enum):
    IDLE = "idle"           # ready for a prompt: its turn has ended, or it has just started and is waiting
    NON_IDLE = "non_idle"   # anything else: starting, a turn running, a permission prompt or question, or not known yet

@dataclass(frozen=True)
class StateInfo:
    state: SessionState
    since: float            # when this state began
    source: str             # "hook" | "screen" | "unavailable"
    detail: str = ""        # for people, not for decisions: "done", "working", "input", "unknown"
```

Hooks first (Claude, Codex), the screen's busy marker and stillness as fallback (Antigravity, Codex before its first prompt); a still screen showing the busy marker is `NON_IDLE`. `idle` and `done` are `IDLE`; `working`, `input` and `unknown` are `NON_IDLE`. A session at a permission prompt is `NON_IDLE`: sending to it would answer the prompt. An ended session has no state: it leaves `Sessions.list()` and is in `Sessions.list_past()`.

`session.wait(IDLE, after=t)` returns at the first `IDLE` whose `since` is at or after `t`, so a caller that sent a prompt at `t` waits for the end of that turn, not an `IDLE` from before it.

### 3.4 `PastSession`

```python
@dataclass(frozen=True)
class PastSession:
    id: str; project: str; tool: str
    conversation_id: str           # the tool's own id; what resume takes
    work_dir: str; display_name: str; description: str
    title: str | None              # the tool's AI title, as last seen
    started_at: float | None; ended_at: float | None
    last_active: float | None      # when the tool last wrote its transcript

    def messages(self) -> list[Message]
    def stats(self) -> dict                          # prompts, replies, tokens, bytes
    def transcript_files(self) -> list[Path]
    def resume(self, *, name="", on_progress=None, **start) -> Session   # Sessions.start with resume=conversation_id
    def delete(self) -> None                         # from the tool's store, and the record
```

- **History is what the record file keeps** (3.6): the sessions agentop started that have ended, newest first. A session resumed several times is listed once, by its newest record, and one whose conversation a running session holds is left out.
- **Only what is asked for is read.** Duplicates and running conversations are decided over every record, then the records are narrowed to the project (or the id or name asked for) before any transcript is looked for, a tool's all together (`Harness.find_transcripts`). Agent session IDs never recorded are looked up for those records only: a session whose agent moved to another project's conversation without agentop seeing it moves the listing there once its own project is listed.
- **Resume makes a new running session**, with a new id and the same conversation, project and work dir; the old record stays history.

### 3.5 Harness (`core/harness.py`, implemented in `agentop.harnesses`)

What differs between agent CLIs while one runs, and how each keeps its conversations. `Harness` holds the defaults; `ClaudeHarness`, `CodexHarness` and `AntigravityHarness` override what their tool does differently. `harness.register(*harnesses)` makes them the core's.

```python
class Harness:
    name: str; binary: str
    shell_timeout: float; start_timeout: float; idle_seconds: float; mouse: bool
    def matches(self, proc_name, cmdline) -> bool
    def start_session(...); def resume_session(...)         # the command, with model, dirs and hook flags
    def deliver(self, tmux, text)                           # how this tool takes a paste
    clear_command: str | None
    def clear_context(self, tmux, pid, alive)
    def busy(self, screen) -> bool
    def input_problem(self, screen) -> str | None           # why it can't take input now
    def conversation_id(self, pid) -> str | None
    def transcript_files(...); def conversation_reader(path); def token_usage(path)
    def delete_session(self, conversation_id)
```

### 3.6 The record file

One file, `~/.agentop/state/sessions.json`, under one lock, holds every session the core knows, running and ended, each with its project.

- **Retention by count, per project.** Running sessions are always kept. Of the ended ones, the newest 100 are kept for `default` and the newest 50 for every other project.
- A write never saves over a file it can't read: an unreadable one is moved aside and the write fails once.

## 4 Hooks

| Event | When | Payload |
|-------|------|---------|
| `start` | the tool's process is up | `session` |
| `stop` | the process has exited and the tmux session is gone, whoever ended it | `row` (the service's last view of it) |
| `clear` | `clear` confirmed a new conversation | `session`, `old_conversation_id`, `new_conversation_id` |
| `send_message` | a prompt, command or keys were submitted | `session`, `text`, `kind` (`message`/`command`/`keys`) |
| `change` | the state changed (`IDLE` ↔ `NON_IDLE`) | `old: StateInfo`, `new: StateInfo` |

- `Sessions.on("change", fn)` hears every session; `session.on_change(fn)` one. `start` is only global, since there is no `Session` before it.
- **No `recv_message`.** The app's terminal is a live `tmux attach-session`, so every update on the screen already streams to it. A caller that wants a reply's text waits for the turn to end, then reads it: `session.wait(IDLE, after=sent, stop=...)` then `session.last_reply()`. Dialogue, the one such caller, still polls the state itself.
- Hooks are notifications, after the fact, never vetoes. Policy (read-only, limits) is checked by the caller before it calls the core.
- Handlers run on the core's event thread, one at a time and in order; an exception is logged and dropped.
- Events come from one **monitor**, a thread that ticks the hook files and screens. The service runs it and publishes each state on the core's socket, where other processes (the CLI's waits, dialogue runners) read it.

## 5 Projects

A project is a name, a folder, `~/.agentop/projects/<name>/`, and agentop's record of it in that folder's `.project/`. Every session belongs to one; `default` is the Sessions feature's. A project doesn't decide where its sessions work; whoever starts a session does (5.3).

### 5.1 `Projects`

```python
from agentop.core import Projects, Project, ProjectState

Projects.list(*, owner=None, state=ProjectState.OPEN) -> list[Project]   # closed ones are listed by owner
Projects.get(name) -> Project                                              # raises ProjectNotFound
Projects.find(name) -> Project | None
Projects.create(name, *, owner="core", welcome="", instructions="", settings=None, fresh=False) -> Project
Projects.default() -> Project                                              # made on first use
Projects.root_dir() -> Path                                                # ~/.agentop/projects (AGENTOP_HOME moves it)
Projects.split_target("other/dev") -> ("other", "dev")
Projects.is_valid_name(name) -> bool
```

### 5.2 `Project`

```python
class ProjectState(str, Enum):
    OPEN = "open"
    CLOSED = "closed"          # its record dropped; its folder kept, to be created again on

class Project:
    name: str
    info: ProjectInfo          # name, owner, dir, created_at, welcome, instructions, settings
    state: ProjectState        # OPEN or CLOSED
    owner: str                 # who made it: "core" (default), "relay", "dialogue", ...
    created_at: float | None; welcome: str; instructions: str; settings: dict
    record: dict               # the record as stored
    dir: Path                  # ~/.agentop/projects/<name>/
    def data_dir(self, plugin_id) -> Path          # dir/.project/<plugin_id>/, a plugin's own files

    # sessions
    sessions: list[Session]                        # Sessions.list(project=name)
    past_sessions: list[PastSession]               # Sessions.list_past(project=name)
    def get_session(self, name_or_id) -> Session   # display name or id; raises SessionNotFound, OpsError when several
    def get_past_session(self, id) -> PastSession
    def start_session(self, tool, work_dir=None, **start) -> Session   # Sessions.start here, in dir unless told
    def move_session(self, id, to: Project)
    def on_session_start(fn); def on_session_stop(fn)

    # record
    def save(self, *, welcome=None, instructions=None, settings=None)
    def close(self)                                 # refuses while its sessions run
    def layout(self) -> dict | None; def set_layout(self, layout)
```

`project.close()` refuses while the project has running sessions; stopping them first is `ops.close_project` (section 6).

### 5.3 Work dirs, and Files and Changes

A session's **work dir** is where its agent works, and the only folder Files and Changes show for it. The code that starts the session chooses it:

| Who starts it | Its work dir |
|---------------|--------------|
| Relay's Paxton and Fox | the project's folder, `project.dir`: Files and Changes then show everything in the project |
| A session from the Sessions feature (`default`), such as `agentop-dev` | the folder it was started in, often a repository |
| A dialogue's agents | the dialogue project's folder |

Files and Changes take a folder and nothing else. The folder comes from the service, never from the client, since a route that took any path would read any file: a plugin route asks for a session's work dir with `api.work_dir_route`, and the service resolves `?session=<id>` (running or ended) to its `work_dir`. When a work dir is a project's folder, the service also hides `.project/` inside it.

```python
@api.work_dir_route("/changes")
async def list_changes(root: Path):
    return await asyncio.to_thread(repos.changes, root)
```

## 6 Ops (`agentop.ops`)

A collection of convenient operations. Each is a short series of `agentop.core` calls, plus the policy every caller should apply the same way. Ops keep no state, block until done, and raise `OpsError` (with `matches` when a name meant several sessions). The CLI calls them in its own process, and the service calls them from its routes, so `agentop send` and `POST /send` do the same thing; a plugin may use them or go to the core directly.

### 6.1 Sessions

| Op | Made of |
|----|---------|
| `ops.list_sessions(project=None)` | `Sessions.list(project=...)` |
| `ops.find_session(target, project=None) -> Agent` | `Projects.split_target` → `project.get_session(name)`; else a tmux name in any project, with or without its `-<suffix>` |
| `ops.start(tool, work_dir, *, project="default", name="", model=None, prompt=None, readonly=False, counted=True, on_progress=None)` | check `max_active_sessions` (`ops.make_room` if it should) → `project.start_session(Sessions.start(...))` → if `prompt`: `session.wait(IDLE)` → `session.send(prompt)` |
| `ops.stop(target, project=None)` | `find_session` → `Sessions.stop(id)` (`detached=True` when it is `Sessions.current_id()`) |
| `ops.send(target, text, *, sender=None, header=True)` | `find_session` → not read-only → add `[agentop send from <sender>]` → `session.send(text)` |
| `ops.clear(target)` | `find_session` → not read-only → `session.clear()` |
| `ops.rename_session(target, name)` | `find_session` → `Sessions.rename(id, name)` |
| `ops.close_idle(hours)` | `Sessions.list()` → `IDLE` for longer than `hours` by `state_info.since` → `Sessions.stop` each |
| `ops.make_room()` | the counted session `IDLE` longest → `Sessions.stop` |
| `ops.current_session()` | `Sessions.current_id()` → `Sessions.get(id)` |

### 6.2 History

| Op | Made of |
|----|---------|
| `ops.history(project=None)` | `Sessions.list_past(project=...)` (`agentop past-session list`, `GET /core/projects/{name}/past_sessions`, v2's `GET /history`) |
| `ops.resume(history_id)` | `Sessions.get_past(id)` → check `max_active_sessions` → a free name in its project → `past.resume(name=...)` |
| `ops.delete_history(history_id)` | `Sessions.get_past(id).delete()` |

### 6.3 Projects

| Op | Made of |
|----|---------|
| `ops.create_project(name, *, owner, welcome="", instructions="", tool=None)` | `Projects.create(...)`; with `tool`, the owner's first session through `ops.start(tool, project.dir, project=name)` |
| `ops.close_project(name)` | `project.sessions` → `Sessions.stop` each → `project.close()` |
| `ops.move_session(target, to_project)` | `find_session` → `project.move_session(id, Projects.get(to_project))` |

### 6.4 Today's `ops.py` against this

| Today | After |
|-------|-------|
| `get_sessions(with_meta)` | `list_sessions` (token usage and titles stay the tracker's slow tick, 8.5) |
| `current_session()` | `current_session()` |
| `accepts_prompts(row)`, `is_valid_short_name()` | inside `send` and `clear`; `Projects.is_valid_name` |
| `start(...)`, `_place`, `_launch_params`, `_record_start` | `start`; naming in `project.start_session`, the record in `Sessions.start` |
| `first_prompt(...)` | `start(..., prompt=...)` |
| `resume_session(...)` | `resume` (from a `PastSession`) |
| `stop(..., pane=, agent_alive=, guard=)` | `stop`; the pinned-pane checks are the core's default |
| `stop_detached`, `_stop_now` | `stop` (`Sessions.stop(detached=True)`) |
| `find_session`, `_bare` | `find_session` |
| `send(...)` | `send` |
| `clear(...)` | `clear` |
| `get_saved_sessions`, `delete_saved_session` | `history`, `delete_history` |
| `SessionStore.close_idle`, `make_room`, `ops.idle_to_close` | `close_idle`, `make_room` |

## 7 What changes for today's callers

| Now | After |
|-----|-------|
| `ops.start` → `Harness.start_session` → `launcher.launch` | `ops.start` → `project.start_session` (name) → `Sessions.start` (record, launch) |
| `ops.stop` calls the core's `stop_agent` | `Sessions.stop(id)`; `ops.stop_detached` → `Sessions.stop(id, detached=True)` |
| `ops.send` → `agent.deliver` | policy, then `session.send` (`session.send_to` between sessions) |
| `agentop send` → the CLI's `deliver()`, through the service when it runs | `ops.send` in the CLI's own process (8.3) |
| Dialogue `Actor.send` / `receive` over the feed socket | Not yet: `session.send`, `session.wait(IDLE, after=sent, stop=...)`, `session.last_reply()` |
| Projects `wake.Pane`, `fetch` of the feed, waiting on `done` | `session.state`, `session.on_change` to `IDLE`, `session.send` |
| Relay `PromptPane`, `StopPane`, its own typing lock | `session.clear()`, `session.stop()`, `session.send()`; the pinned-pane checks are the core's default |
| Input bar `Session.send_keys`, `CapturePane` | the service's `/send` and key routes → `ops.send`, `session.send_keys`, `session.read()` |
| `SessionStore` rows' busy and waiting from the attention plugin | `session.state`; attention keeps only "needs you" |
| `SessionStore` listing unmanaged agents from `scanner.py` | gone |
| `PluginAPI.status_feed` | `Sessions.on` |
| Changes and the File viewer reading store rows' `cwd`, `projects.folder(name)` | a `root` from `api.work_dir_route` (5.4) |
| Plugins writing under `projects.meta_dir(name)` | `Projects.get(name).data_dir(plugin_id)` |

## 8 How the other parts use it

### 8.1 Ground rules for every caller

- The core is a **synchronous, thread-safe library**: every call blocks until it is done (`start` until the process is found, `stop` until it has exited, `clear` until the new conversation shows). The service calls it with `asyncio.to_thread`; the CLI and runners call it directly.
- Hooks run on the core's event thread. An asyncio caller hands them to its loop with `loop.call_soon_threadsafe`; it never does slow work in the handler itself.
- Errors are typed: `SessionNotFound`, `StartFailed`, `NotReady(reason)` (dialog open, draft in the input line, not idle), `PasteError`, `ClearFailed`. Each caller turns them into its own form: an exit status and a message (CLI), an HTTP status (API), an error frame (WebSocket).
- **Policy is checked before the core is called, by the caller**: read-only, over `max_active_sessions`, who may send to whom. The core only refuses what is unsafe for the terminal.
- Callers address sessions by id. Turning what a person typed (`deploy`, `other/dev`, a display name) into an id is `ops.find_session`'s job.

### 8.2 The core operations: the CLI and `/api/v3/core`

The CLI and the API offer the same operations, each one function in `ops` that returns a plain dict: `agentop … --json` prints exactly what the route answers. A session is named by its id, or by its name in a project (`--project` / `?project=`; the CLI also takes `<project>/<name>`). The routes are in [0_09_api.md 4](0_09_api.md#4-projects-and-sessions-core).

| Operation | CLI | API | `ops` |
|-----------|-----|-----|-------|
| List projects | `agentop project list` | `GET /core/projects` | `list_projects()` |
| A project's info and state | `agentop project show <name>` | `GET /core/projects/{name}` | `get_project(name)` |
| A project's sessions | `agentop project sessions <name>` | `GET /core/projects/{name}/sessions` | `project_sessions(name)` |
| Create a project | `agentop project create <name>` | `POST /core/projects` `{name}` | `create_project(name)` |
| Close a project (stops its sessions, keeps its folder) | `agentop project close <name>` | `POST /core/projects/{name}/close` | `close_project(name)` |
| Start a session in a project | `agentop start <name> --tool T --project P [--cwd] [--model] [--prompt]` | `POST /core/projects/{name}/sessions` `{tool, name, work_dir, model, prompt}` | `start_session(project, tool, name, ...)` |
| A session's info (static) | `agentop show <session>` | `GET /core/sessions/{session}` | `get_session(session)` |
| A session's state (`IDLE` / `NON_IDLE`) | `agentop state <session>` | `GET /core/sessions/{session}/state` | `session_state(session)` |
| Send a prompt | `agentop send <session> <prompt>` | `POST /core/sessions/{session}/send` `{prompt, sender}` | `send_prompt(session, prompt)` |
| Clear its context (`--after-turn`, CLI only: when its turn ends) | `agentop clear <session>` | `POST /core/sessions/{session}/clear` | `clear_session(session)` |
| Stop it | `agentop stop <session>` | `POST /core/sessions/{session}/stop` | `stop_session(session)` |
| Rename it (its id and tmux session stay) | `agentop rename <session> <name>` | `POST /core/sessions/{session}/rename` `{name}` | `rename_session(session, name)` |
| A project's past sessions | `agentop past-session list` | `GET /core/projects/{name}/past_sessions` | `list_past_sessions(project)` |
| A past session's info and transcript stats | `agentop past-session show <session>` | `GET /core/past_sessions/{session}` | `get_past_session(session)` |
| Its conversation | `agentop past-session conversation <session> [--last N]` | `GET /core/past_sessions/{session}/conversation?last=` | `past_session_conversation(session, last=)` |
| Resume one | `agentop past-session resume <session> [--name]` | `POST /core/past_sessions/{session}/resume` `{name}` | `resume_past_session(session, name=)` |
| Delete one's conversation | `agentop past-session delete <session>` | `DELETE /core/past_sessions/{session}` | `delete_past_session(session)` |

- Errors: not found is exit 1 / 404; not now (`NotReady`: busy, a draft or dialog on screen) or a name that means several sessions is exit 1 / 409; anything else refused is exit 1 / 400.
- A plugin's project (Relay, a dialogue) is created and closed by its plugin; these refuse it and say where.
- Without `--cwd` / `work_dir`, a session works in its project's folder. Its state comes from the service's monitor: without the service running, it is `NON_IDLE` (`unknown`).
- The routes the app uses today (`/sessions`, `/projects`, `/send`) stay as they are until the app moves onto `/core`.

### 8.3 The CLI

The CLI never goes through the service. Its commands call ops (or the core) in its own process, with or without the service running; the core's locks (typing, the record file, one monitor per tmux server) are files under `state/`, shared by every process. This matters most for `agentop send`: agents run it from their own sessions (the `handoff` skill), and it must work whether or not the service is up.

```python
# agentop send deploy "run the tests"          (from an agent's session, by the handoff skill)
session = ops.send(args.target, text, project=own_project, sender=ops.current_session())
print(f"Sent to {session.display_name or session.id}.")             # OpsError → message, exit 1

# agentop stop deploy        (from inside itself, ops.stop detaches)
ops.stop(args.target, project=own_project)

# agentop clear deploy
ops.clear(args.target)                                          # "deploy isn't idle" → exit 1

# agentop start --tool codex --cwd . --name deploy
session = ops.start("codex", os.getcwd(), project=own_project, name="deploy", prompt=args.prompt)

# agentop list / agentop past-session list
ops.list_sessions(); ops.list_past_sessions(project)

# agentop project create | close | show | list
ops.create_project(name, owner="core"); ops.close_project(name)
Projects.get(name).sessions; Projects.list()
```

New commands the core makes cheap, if wanted:

```bash
agentop state deploy             # IDLE since 12:03:10 (done, from hook)
agentop wait deploy              # blocks until it is idle; exit 1 on timeout
agentop read deploy --last       # the last reply, from the transcript or the screen
```

`wait` uses `session.wait(IDLE, after=...)`: events from the service's socket when the service runs, else a monitor in the CLI process for that one session.

### 8.4 The API service (`/api/v3`)

Every `/api/v3/core` route calls the same `ops` function as its CLI command, in a thread, and answers its dict ([0_09_api.md 4](0_09_api.md#4-projects-and-sessions-core)). `SessionStream` holds no actions: it is a view of the tracker's rows, each with its `state`, and its only background work is idle closing (`ops.close_idle`); the tick is the tracker's (8.5). What only the app needs is under `/ui`; files, changes, transcripts and memory are plugins' (`api.work_dir_route`, 5.4).

Plugins keep their `PluginAPI`. `api.status_feed` is replaced by `api.core`, the same module, so a plugin writes `api.core.Sessions.on("change", ...)` and can be given a fake core in tests.

### 8.5 The events WebSocket (`/core/events`)

The stream registers once at startup and turns core events into the frames the app already reads, so the UI changes little:

```python
for name in ("start", "stop", "clear", "change", "send_message"):
    Sessions.on(name, lambda event: loop.call_soon_threadsafe(store.on_core_event, event))
```

| Core event | Frame on `/core/events` | Plugin listener event (`api.on`) |
|------------|----------------------|----------------------------------|
| `start` | `session.upserted` (`NON_IDLE`, "starting") | `session.started` |
| `change` | `session.upserted`, with `state: {state, since, source, detail}` | `session.state` (new) |
| `send_message` | none (the sender already knows) | `session.sent` (new): Memory and Projects can log prompts without reading the terminal |
| `clear` | `session.upserted` (new `conversation_id`) | `session.cleared` (new) |
| `stop` | `session.removed`, and History's list changes | `session.exited` |

Status no longer waits for a scan tick, so idle and non-idle reach the app as soon as the monitor sees them. The `scan` listener event stays for plugins that want the whole list, sent from the store's tick.

**The slow tick and metadata.** Every fifth tick (about 10s) the rows' volatile fields (runtime, memory) are published and the tools are asked what each session is doing (`with_meta`: session ID, title, token usage, remote control). That read runs on a thread of its own, without the lock a publication holds, so ticks and `refresh()` go on publishing sessions that appear, change and end while it runs. The due tick waits up to 0.5s for it, so a quick read is published once; a slow one is published when it lands. One read runs at a time: a due tick that finds one running only publishes. A session whose read fails keeps what it had, and the others are unaffected; a read that never returns stops metadata for all until it does.

A result is kept for a row only if the row is still the process it was read from (same PID, started before the read). It never brings back a row, and a record field written after the read began is left as it is. A session that ended during the read still gets its ID and title on its own record, so History can resume it. `start()` still awaits one whole read, so the first rows served have their metadata, and `stop()` doesn't wait for one in flight. `tracker.last_scan` is the fast scan, without the tools' fields.

**Reading live transcripts** (`harnesses/live_log.py`). A live session's transcript is read once and then only what was appended, so the cost of a read follows what was written, not the length of the log. What is kept per agent process is a summary (Claude: the last title, the usage totals and the IDs of the messages counted, about 120 bytes each; Codex: the last running total), the file's identity, size and times, and the first and last 4 KiB of what was read; at most 64 logs, and those of ended processes are dropped. An unchanged file (same device, inode, size, mtime and ctime) isn't read. A file that grew is continued only if those two 4 KiB windows still match; anything else (another file, shorter, the same size with new times) is read from its start, as is a compressed rollout whenever it changes. A line without its newline counts, and is read again later. Session IDs and remote-control fields come from `sessions/<pid>.json` or Codex's database every time.

Two rewrites would go unnoticed. One changes bytes in place, at the same length, between the two windows, and also leaves the file longer than before. The other changes a file without changing its size within the same filesystem timestamp tick as the last read. Claude Code and Codex write these logs by appending; a record removed or rewritten with another length moves every byte after it, so the end window no longer matches, and their lines carry their own IDs and timestamps.

### 8.6 The terminal WebSocket (`/core/sessions/{id}/terminal`)

The terminal stays a PTY running `tmux attach-session`, bridged in `service/v3/core/terminal.py`. It streams everything the agent draws, as it draws it. It is the one caller that types raw bytes, so it uses the two low-level exports and nothing else:

```python
argv = Sessions.attach_argv(id, read_only=read_only)               # the tmux command, exact target, private socket
...
async def on_input(data: bytes):
    with Sessions.typing(id, wait=False, owner_input=True):        # TypingBusy → drop the frame, as now
        os.write(pty_fd, data)
```

- `Sessions.typing(id)` is the same lock `send_message`, `clear` and `stop` take, so a person's keystrokes never interleave with a prompt agentop is pasting; `owner_input=True` records that a person typed, which the core's checks (and Projects' wake) read before typing for anyone else.
- Whether this attach is read-only (a dialogue's agent, `?readonly=true`) is decided by the service from `session.readonly` before it calls `attach_argv`; the core just builds the flags.
- The size frame for read-only attaches, the browser-client registration and `client-result` frames stay in the service.

### 8.7 Plugins

```python
# Dialogue: one turn (to replace Actor.send / Actor.receive); stop ends the wait when the dialogue stops
sent = time.time()
session.send(prompt)
if session.wait(SessionState.IDLE, after=sent, timeout=1800, stop=stopping.is_set):
    reply = session.last_reply()

# Relay: wake an idle Fox when it goes idle with nothing typed
def on_change(event):
    if event.payload["new"].state is SessionState.IDLE and has_progress(project):
        try:
            fox.send(wake_prompt(project), when_idle=True)
        except NotReady:
            pass                                             # a draft or a dialog: try on the next change
fox.on_change(on_change)

# Relay: start Fox in the project's folder; clear it between tasks
fox = Projects.get(name).start_session("codex", display_name="Fox")
fox.clear()                                                  # NotReady → record and retry later

# Attention: "needs you" is an IDLE nobody has looked at since it went idle
api.core.Sessions.on("change", lambda e: attention.mark(e.session_id, e.payload["new"]))

# Changes: a folder in, its repositories' changes out
@api.work_dir_route("/changes")
async def list_changes(root: Path): ...
```

### 8.8 Who runs what

| Process | Calls the core for | Gets events from |
|---------|--------------------|------------------|
| `agentop serve` | everything; it runs the monitor | the monitor, in-process; publishes them on the core's socket |
| `agentop` CLI | start, stop, send, clear, list, history, read | the socket when the service runs; else its own monitor, only while `wait` runs |
| Dialogue runner (`python -m ...dialogue.runner`) | send, wait, read, stop | the socket; its own monitor for its sessions when the service is down, so a dialogue survives a restart as today |
| Tests | the public API | a monitor started by the test, on the private tmux socket |

## 9 Decisions

| Question | Decision |
|----------|----------|
| Agents the core didn't start | Ignored: not listed, not watched |
| Status states | Two: `IDLE` and `NON_IDLE`. Starting, working, a permission prompt and unknown are all `NON_IDLE`; `detail` says which, for people only |
| Session records | One file, `state/sessions.json`, every record with its project; ended sessions kept per project: the newest 100 in `default`, 50 in others |
| `recv_message` | Dropped (section 4): the terminal streams the screen, and the one caller that wants a reply's text asks for it after the turn ends |
| `agentop send` | Calls `ops.send` in its own process, never through the service. The input bar calls the service's `/send`, which calls the same `ops.send` |
| Work dir | A session's, chosen by whoever starts it. Files and Changes take a folder; the service gives them the session's work dir |

## 10 Migration, in steps that each keep `tests/` green

1. Create `agentop/core/` with the public API as a facade over today's modules; add the import-rule test, with today's violators allow-listed.
2. Move `tmux.py`, `launcher.py`, `agent_instance.py`, `actor.py`, `signals.py`, `signal_hook.py` in; split `Driver` out of `AgentCli`.
3. Move the attention `Watcher` and the feed socket into `core/status` and `core/events`, with the two states; attention becomes a `Sessions.on("change")` listener.
4. Move the records, history and transcripts into the core: the per-project `sessions.json` files into `state/sessions.json` with count retention (`core/records.py`), `history.py` and `transcripts.py` into `core/history.py` and `core/transcripts.py`; `core.history_list`, `PastSession`. The History API and `agentop history` move onto them. Drop the unmanaged-agent scan.
5. Turn `projects.py` into `agentop.projects` (`Project`, `dir()`, `data_dir()`, `sessions()`, `history()`, `start_session`), with the old dict functions kept as wrappers until their callers are gone.
6. Rewrite `ops.py` as section 6; `agentop send` calls `ops.send` directly; the CLI and the API routes call ops only.
7. Give Files and Changes a folder (`api.work_dir_route`), and port the other plugins one at a time (Input bar, Dialogue, Relay), removing each from the allow-list. Done when the list is empty.

## 11 Where the migration stands

Done on the `core-refactor` branch, a commit each, `tests/` at its baseline after every one:

| Step | What was done |
|------|---------------|
| 2 | `tmux`, `launch`, `control`, `hooks`, `signal_hook`, `feed`, `conversation`, `transcripts`, `history`, `records` are in `agentop/core/`; each tool's `Driver` is in `core/drivers/`, and its `AgentCli` subclasses it. |
| 3 | The `Watcher` is `core/monitor.py`, the socket `core/feed.py`; the service's store runs them and emits `change`. A status is `idle` or `non_idle`, with `detail` |
| 4 | `state/sessions.json` with count retention and `work_dir`; each project's file moves in once. `core/live.py` lists only agentop's tmux sessions, so `scanner.py` is gone. `agentop history` reads `core.history_list` |
| 1 | `agentop.core` exports the interface of section 3 (`core/api.py`, `core/events.py`); `tests/unit/agentop/test_boundaries.py` holds rule 1 and rule 2, with the files still reaching into the core listed |
| 5 | `Project`, a `dict` subclass, so `projects.get` and the rest return it and their callers are unchanged |
| 6, partly | `ops.send`, `ops.clear`, `ops.ask`, `ops.wait`, `ops.clear_and_send` go through `core.Agent`; `agentop send`, Projects' wakes and Relay call `ops.send` directly; `POST /sessions/{id}/clear` |
| 7, partly | `api.work_dir_route` and `api.inside`; Changes and the diff view take a folder. The Dialogue's `Actor` is the plugin's, on `Sessions.state_info` |
| Objects | The interface of sections 3 and 5: `Sessions` (`core/sessions.py`, was `core/api.py`'s functions) and `Projects` (`core/projects.py`, was `agentop/projects.py`); `Session` (was `Agent`), `PastSession`, `Project`, `SessionInfo`, `ProjectInfo`, `SessionState` (was `State`), `StateInfo` (was `Status`) and `ProjectState` in `core/models.py`. `core/driver.py` is the `Driver` interface and registry (was `core/drivers/base.py`); each CLI's driver is in `agentop/drivers/`. `ops.start` and `ops.resume_session` start through `Sessions.start`. `agentop/projects.py` re-exports the record functions, as dicts, for the callers not moved yet |
| Harnesses | `agentop/drivers/` and `agentclis/` are one package, `agentop/harnesses/`, one module per tool; `core/driver.py`'s `Driver` is `core/harness.py`'s `Harness`, and `Sessions.driver` is `Sessions.harness` |
| CLI and API | The core operations of 8.2, in `ops`, behind both the CLI and `/api/v3/core` (`service/v3/core/routes.py`), with the same dicts; `agentop show`, `agentop state` and `agentop project sessions` are new; `agentop project create/close` are the core's; a typed project's are its plugin's (`agentop relay create`) |
| Tracker | `core/tracker.py`'s `SessionTracker` does the service's scan and publishes it as core events: `update`, `remove`, `scan`, and `start`/`stop` for sessions other processes start or end (`events.first_start` announces each start once). The service's `SessionStream` only listens and pushes. Idle closing is `ops.close_idle` |
| Files | `models.py` is plain data and imports nothing of the core; `Session` is in `session.py` with start, the scan (was `live.py`) and stop (was `control.py`'s `AgentInstance`), `PastSession` in `past_session.py`, `Project` in `project.py`, project records in `project_records.py`. The status code is in `core/status/`. Imports in the core and harnesses are at the top of each file, one way, and `tests/unit/agentop/test_boundaries.py` keeps them there |
| Projects | Every caller uses `Projects` and `Project`; `agentop/projects.py` and its dict functions are gone. `Projects` also holds what goes by a name, open or not (`folder`, `meta_dir`, `exists`, `kept`, `is_valid_name`, `locked`, `DEFAULT`, `CORE`, `META_DIR`); `Project.to_dict()` is the record as the API shows it. The Projects plugin and the Coordinator are gone; Relay is the only typed project, and a dialogue's Host is the Dialogue plugin's |

Where it differs from the sections above:

- **Module names.** The listing that replaced the scanner is `session.py`'s scan; `ops.get_sessions` is `Sessions.list()` as rows. The hook is `agentop/cli_hook.py`, a script that uses nothing from agentop. A running session keeps the path it started with, so moving the script costs that session its hook status until it is resumed, but blocks nothing.
- **`stop` events** come from the service, when a running session leaves its list, not from `Agent.stop` in whichever process called it.
- **Events stay in the process** that emits them: a handler in the CLI hears only the CLI's own. The service's `change` reaches other processes only as the state on the feed socket.

Left to do:

- Port the files in `STILL_REACHING_IN` (`tests/unit/agentop/test_boundaries.py`) onto `agentop.core`: the CLI, the service's terminal, the Input bar and Relay (boundary, workers, recovery, wake). Relay's pinned-pane typing and stopping is the largest; it should become the guarded `Agent.send_message` and `Agent.stop` of 3.2.
- The rest of section 6: `ops.resume` on `PastSession.resume`, `ops.stop` on `Sessions.stop`, `max_active_sessions` applied to `/api/v3` starts.
- Session rows and the API still call a session's folder `cwd`; renaming it `work_dir` reaches the UI and the API schema.

