# Architecture

The core frontend library and shared tmux-session registry are described in [Frontend SDK](0_03_01_frontend-sdk.md).

## 1 Overview

agentop has two parts: the core, which detects and manages agent sessions and serves the app and its API, and plugins, which add features on top (Projects, Dialogues, Waiting for input, the File viewer, Memory, Email code, the Input bar). Why it is built this way is in [0_00_design.md](0_00_design.md).

```
 ┌──────────────┐   ┌───────────────────┐
 │   Web app    │   │  Tauri desktop    │     both show the ui/ build
 │  (browser)   │   │  wrapper          │     that the service serves
 └──────┬───────┘   └───┬───────────┬───┘
        │ HTTP + WS     │ HTTP + WS │ on a PC: starts `agentop serve`
        │               │           │ on open, SIGTERM on close
 ┌──────▼───────────────▼──┐  ┌─────▼──────────────┐
 │  agentop service        │◄─┤ systemd --user,    │
 │  127.0.0.1:9775         │  │ by hand, or the    │
 │                         │  │ desktop app        │
 │  REST /api/v3           │  └────────────────────┘
 │  WS   events, terminal  │
 │  static web app         │
 │  SessionStream, plugins │
 │    ops / projects /     │
 │    agentop.core         │
 └──────┬──────────────────┘
        │ tmux new-session / attach-session
 ┌──────▼──────────────────┐        ┌─────────────────────┐
 │ user's tmux server      │◄───────┤ agentop CLI, plain  │
 │ agent sessions          │        │ `tmux attach`       │
 └─────────────────────────┘        └─────────────────────┘
```

### Repository layout

Run both deterministic Python suites with `python -m pytest`. Unit tests in `tests/unit/agentop/` and integration tests in `tests/integration/agentop/` follow the Python source layout. Shell-script integration tests live in `tests/integration/scripts/`. Both suites use `tests/support/` for shared helpers and `tests/conftest.py` for shared pytest fixtures.

The default is eight workers. Use `-n 0` for small selections to avoid worker startup overhead. On a large host, time a full run with `-n 16` before opting in. The benefit depends on the host and its load.

```
src/agentop/
  cli.py                 CLI entry point (the `agentop` command)
  harnesses/             One module per agent tool: everything that differs between tools; catalogue.py, which tools
                         this host has and the models each lists, in ~/.agentop/harness_catalogue.json (docs/0_04_sessions.md 2)
                         oneshot.py runs a tool's one-shot command (ask), with no tmux; transcript_index.py finds many
                         sessions' transcripts, listing a folder again only when it changed; live_log.py reads a live one
                         only from where it got to
  core/                  The sessions' core (docs/0_02_core.md): agents in tmux, their status and records. Only its
                         interface, agentop.core, is for the rest of agentop
    models.py            Plain data: states, infos, results (StartResult, StopResult, Sent), errors (OpsError, StartFailed),
                         prompt limits; imports nothing of the core
    session.py           Session, and starting, listing (the scan of agentop's tmux sessions) and stopping one
    past_session.py      PastSession: an ended session, to read, resume or delete
    project.py           Project; project_records.py its record on disk
    sessions.py          Sessions: every session; projects.py, Projects: every project
    harness.py           The Harness interface each tool implements, its typing lock and registry
    launch.py            Starts an agent in its own tmux session, the same way for every tool
    records.py           The record of every session agentop started: state/sessions.json
    history.py           Ended sessions, to list, resume or delete
    status/              A session's status, idle or non_idle:
      hooks.py           The tools' lifecycle hooks, read back as a status; agentop/cli_hook.py is the hook itself
      monitor.py         Ticks hooks and screens into each session's status
      health.py          Whether a started agent can go on, judged from observations alone (docs/0_04_sessions.md 7)
      observe.py         Makes those observations: tmux, the process, the screen, the hooks; it only reads
      feed.py            Publishes status, in the service and on its socket for other processes
    tracker.py           The service's scan, published as core events
    events.py            The core's hooks: start, stop, clear, send_message, change
    transcripts.py       A session's transcript files, from the tool or a plugin's archive, and History's stats
    conversation.py      What every transcript reader shares (Message, JSONL, .zst)
    tmux.py              tmux subprocess wrappers
  files.py               A session folder's files and git changes
  ops.py                 Operations the CLI and the service share, each a few core and projects calls, with their policy
  measure.py             What the service measures of itself, in fixed memory, for /conn/diagnostics (docs/0_09_api.md 3.1)
  jsonfile.py            Atomic JSON writes; an unreadable state file is moved aside
  projects.py            Projects: a name, a folder, and its sessions (docs/0_13_00_projects.md); Project objects
  paths.py               Where agentop keeps its files (~/.agentop)
  skills/                Skills `agentop serve` installs for the agent tools
  plugin.py              What the core does with a plugin without the service: its plugin.toml, saved flag and CLI commands
  api.py                 The service's FastAPI app: /api/v3, plugin routes, the web app; serve (`agentop serve`)
  service/v3/            /api/v3, one folder per area as its paths are, each with its routes.py; and
                         service_control.py (stop, restart),
                         self_update.py (runs scripts/self-update.sh), openapi_export.py (prints /api/v3's schema)
    common/              What the areas share: Context and its dependencies, models, the service's own facts, socket close codes
    auth/                /auth, sign in with the service token; /auth/ticket, a socket's one-use ticket
    core/                /core: the core operations, the CLI's; the sockets /core/events and /core/sessions/{id}/terminal (sockets.py, terminal.py)
    plugin/              /plugin/list, /plugin/{id}/enable, /disable; a plugin's own /plugin/{id}/… is its plugins/{id}/routes.py
    ops/                 /ops/update, /ops/restart, /ops/stop, /ops/signout
    conn/                /conn/health (no token), /conn/info, /conn/diagnostics, /conn/harnesses, /conn/default_models
  plugins/               attention/, changes/, dialogue/, email_code/, files/, input/, memory/, relay/, viewer/, ...: one folder per plugin
                         relay/: what looks, decides, carries out and shows is in modules of its own (docs/0_13_01_relay.md
                         6.2 health and status, 7.7 launches, 7.10 recovery, 8.6 all parts and their order)
ui/                      The app: React and TypeScript, built by Vite; ui/src/plugins/ holds plugin UIs
webdist/                 The built app (ui/, by scripts/build-ui.sh), served at / (not committed)
desktop/                 The Tauri desktop app: runs this computer's service, shows its UI
scripts/                 Build and release: build-ui.sh, build-app.sh, release.sh; self-update.sh, run by the service;
                         bench-relay-loads.py (loads of Relay state against an earlier revision)
.github/workflows/       desktop.yml (vX.0.0 tags: builds and publishes agentop-desktop)
```

### Technology choices

| Area | Choice | Why |
|------|--------|-----|
| Service | FastAPI + uvicorn | Pydantic models give an OpenAPI schema |
| UI | React 19, TypeScript, Vite | Mature ecosystem for a stateful three-pane app |
| API client | Generated by `openapi-typescript` | One contract; a drifted client fails at compile time |
| UI state | Zustand, fed by the events socket | Small; the server is the source of truth |
| Terminal | xterm.js 6 | [design 5.2](0_00_design.md#52-terminal-library-xtermjs-6) |
| Desktop | Tauri 2 | Uses the system webview |

### Core and plugins

Everything described here is the **core**: always loaded, never switched off. New service-side features are **plugins**, one folder each under `src/agentop/plugins/` (UI under `ui/src/plugins/`), loaded by the core plugin loader, `service/v3/common/plugins.py` (`PluginHost`), which lists them at `/api/v3/plugin/list` and enables or disables them. A plugin can also add `agentop` commands, from a `cli.py` the CLI loads itself, without the service; that, and what both read from a plugin's `plugin.toml`, is in `plugin.py`. A missing, failing, or disabled plugin hides its own feature; Whether a session is idle is the core's: the service runs its monitor whether or not any plugin is on. Plugins hear about sessions through `SessionStream`, which turns each refresh into `session.started`, `session.exited`, `session.closed`, and `scan` events. How plugins work is in [0_12_00_plugins.md](0_12_00_plugins.md). Dialogues (section 5 below) are a plugin, in `src/agentop/plugins/dialogue/`.

## 2 Agent layer

`harnesses/` is the one place for the differences between the agent tools: Claude Code, Codex and Antigravity are each a harness around a model, and each has one module here. Its class implements the core's interface (`core/harness.py`) for what differs while one runs (launching, typing, clearing, reading its status and transcripts), and `harnesses/base.py`'s `Harness` adds the rest (models, one-shot prompts, quota, session metadata, the Memory archive). `harnesses` registers them as the core's harnesses, so the core and the rest of agentop share one object per tool. The rest of agentop asks a tool's `Harness` (`get_agent(name)`) and never names a tool itself: a new tool is a new module, and a change in how a tool works is a change to its module only.

### 2.1 Harness (`harnesses/base.py`)

The interface, with the default for each thing that differs:

| What | Members |
|------|---------|
| Spotting its process | `matches(proc_name, cmdline)` |
| What its screen shows | `read_screen(screen)`: an open dialog, a usage limit, work under way, the input line (helpers in `harnesses/screens.py`); `ticks`, whether a turn's clock redraws every second ([0_04_sessions.md 7](0_04_sessions.md#7-health-after-a-start)) |
| Being installed | `binary` (the program `launch_cmd` runs), `skills_dir()` (where agentop installs its skills for it, or None) |
| Launching and resuming | `launch_cmd`, `get_resume_cmd()`, `shell_timeout`, `start_timeout`, `mouse`, `post_start_hook()`; `start_session()` and `resume_session()` hand these to `core/launch.py` |
| Where its files are | `home` (the user's home unless one is given, as tests do): every path the tool reads is under it |
| Its own session ID, for History | `new_session_id()` and `start_cmd(id)`, for a tool that takes an ID at launch (Claude's `--session-id`); `session_id_after(pid, started)`, the ID from the tool's own records once the process is gone (Codex's log, Antigravity's CLI log) |
| Typing into it | `deliver(session, text)`, which every prompt goes through: it takes the pane out of copy mode, then calls `send_text(session, text)` (bracketed paste, then Enter; no Enter if the paste failed; Codex waits a moment before Enter), `idle_seconds` (how long the screen must stay still before a reply is finished), `boot_seconds` (how long a dialogue waits before its first prompt) |
| Saved sessions | `get_saved_sessions()`, `delete_session()` |
| What it's doing | `get_session_meta()`: session ID, AI title, token usage, bridge URL, from one read of the tool's files |
| One-shot prompts | `ask_cmd(system)`, `ask(prompt, system, cwd, model)` (run by `harnesses/oneshot.py`), `ask_model`: one prompt in, one answer out, no tools and no session saved; the Memory plugin's summaries, reception, the start probe. Claude (`claude --print`), Codex (`codex exec`) and Antigravity (`agy -p`, its conversation deleted after) have it |
| Models and quota | `list_models(run)`, how the installed program says which models it supports without a prompt (Claude's `initialize` control request, `codex debug models`, `agy models`), and `configured_model()`; `listed_models()`, what it last listed (the catalogue), the only models Sessions and Relay offer; `models`, that or else the `builtin_models` roster, what older callers' `--model` takes; `find_model()`/`model_id()` match a label, ID or alias ignoring case and punctuation; `quota()`, the tool's own record of its usage limits, or None (Codex's rollouts have one). Relay's selection reads quota itself, with each tool's own commands (`plugins/relay/quota_readers.py`) |
| Its transcripts | `transcripts_root()` (the tool's own folder), `archive_files(root)` (what the Memory archive copies), `transcript_files(session_id, root)` (one session's files), `transcript_index(folders, root)` (many sessions' files over kept folder listings, as `session_files.TranscriptFinder` looks for Relay's metering), `conversation_reader(path)` (how to read one as prompts and replies), `side_conversation(path)` (a subagent's, left out of History's message counts), `token_usage(path)` (the tokens one file records; a live session's log is read incrementally through `harnesses/live_log.py`), `searchable(relative)` (whether it goes in the Memory search table) |

### 2.2 The tools

| File | Class | Differences |
|------|-------|-------------|
| `claude.py` | `ClaudeHarness` | Bracketed paste. Session ID by PID from `~/.claude/sessions/`; title and token usage from the session log in `~/.claude/projects/<slug>/`; accepts the trust prompt. Archives everything but Claude Code's `memory/` notes; only `<project>/<session>.jsonl` is searchable, not subagents or tool output |
| `codex.py` | `CodexHarness` | Thread by PID from `~/.codex/logs_2.sqlite`, title from `state_5.sqlite`, tokens from the rollout; pre-trusts the folder. Bracketed paste and a settle delay; `boot_seconds = 20`. Archives `sessions/` and `archived_sessions/`, `.jsonl.zst` included |
| `antigravity.py` | `AntigravityHarness` | Title from its CLI log; bracketed paste; `idle_seconds = 15`. Transcripts in `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl`. Conversations from before the rename to Antigravity are only in its binary `conversations/` store, and are not read |

`harnesses/__init__.py` exports `AGENTS`, `get_agent(name)`, `names()` (the CLI's `--tool` choices), `DEFAULT`, the tool used when none is named, `quotas(names)`, each tool's quota windows, `installed()`, the tools the harness catalogue found (`catalogue.py`: on the PATH of the user's login shell, where sessions are typed, or of the service), and `prepare()`.

### 2.3 Getting the host ready (`harnesses.prepare()`, `skills/`)

`agentop serve` makes the harness catalogue before it listens when there is none, then calls `harnesses.prepare()`. It reads the installed tools from the catalogue, and stops with an error when there are none. For each one with a `skills_dir()` (Claude Code and Codex) it installs or updates the skills that ship in `src/agentop/skills/`: each is copied with a `.agentop` marker file, and a copy with the marker is replaced when the skill changes. A folder or link of the user's own with the same name is left alone and logged; a broken link, such as one to where the repo used to keep the skills, is replaced. The installed tools' names go to `GET /api/v3/conn/harnesses` (`installed`), and the start buffer chooses only among those.

### 2.4 Lifecycle signals (`core/status/hooks.py`)

At launch, Claude receives `--settings` hooks and Codex receives session-level hook flags. The hook writes only event name, tool name, kind and time to a session-specific file, never a decision or prompt content. Codex is launched with its hook-trust bypass, so the owner should only run agentop in environments where the hook sources are trusted. The reader maps events to idle, working, input and done; a screen check covers some interruptions and approvals. With no events it falls back to the previous screen detector.

## 3 The core's interface

`agentop.core` is how the rest of agentop starts, stops, clears, sends to and reads sessions, and hears what they do ([0_02_core.md](0_02_core.md)): `core.start(StartSpec)` returns an `Agent`, a handle with `status`, `send_message`, `screen`, `last_reply`, `wait(IDLE, after=)`, `clear` and `stop`; `core.list()` the running ones, `core.history_list()` the ended ones as `PastSession`s. A status is `IDLE` or `NON_IDLE`, with a `detail` (working, input, done, unknown) for people. `tests/unit/agentop/test_boundaries.py` keeps the core from importing anything above it, and the rest from reaching into its modules, besides a list that only shrinks.

The Dialogue plugin's `Actor` (`plugins/dialogue/actor.py`) types a turn with the tool's `deliver`, waits for `core.status` to say the turn ended, and reads the scrollback.

## 4 Session management

### 4.1 Running sessions (`core/session.py`'s scan)

Stateless: on every call it lists the first pane of each of agentop's tmux sessions (the recorded ones, and any `agentop_` one) and finds the agent process under each with its Harness's `matches`. Agents agentop didn't start are not listed. Ops adds each tool's session metadata (`Harness.get_session_meta`).

### 4.1a Where agentop keeps its files (`paths.py`)

Everything agentop writes is under `~/.agentop` (`AGENTOP_HOME` moves it):

| Path | What |
|------|------|
| `config.toml` | Settings you edit |
| `service.json` | The service's name and service token, mode `0600` |
| `state/clients.json` | The signed-in clients, with a hash of each one's token, mode `0600` |
| `state/` | What agentop rewrites as it runs: `sessions.json` (every session agentop started, section 4.2) and its lock, `plugins.json`, `update-status.json`, `update.pid`, `after_turn/` (clears waiting for a turn to end), `after_turn_results/` (helper outcomes for metrics) |
| `projects/{name}/` | Each project's folder ([0_13_00_projects.md](0_13_00_projects.md)), with agentop's record of it in `.project/`: `project.json`, `layout.json`, and for a Relay project its [schema-2 state in `relay.json`](0_13_01_relay.md#9-records-and-guidance-files). Earlier Relay formats remain on disk unchanged. The Sessions feature uses the `default` project. Each dialogue has its own project |
| `logs/` | `serve.log` (a service started by hand), `update.log` |
| `plugins/{id}/` | Each plugin's own files: `store.json` from `api.store`, and anything else under `api.data_dir`. The Memory archive is `plugins/memory/` |

New kinds of files go in one of these folders, not at the top.

### 4.1b Transcripts as conversations (`conversation.py`, `transcripts.py`)

`transcripts.py` lists a session's transcript files, the ones its tool reports (`Harness.transcript_files`). When the tool has deleted them it looks in the archives enabled plugins offer (`api.offer_transcript_archive`; the Memory plugin's is one), which keep each tool's layout, so the same lookup works with the archive as its root. Each tool's `Harness.conversation_reader` reads one of those files as prompts and replies, with what every reader shares in `conversation.py`; the File viewer shows it and the Memory plugin's messages table is built from it. `transcript_stats` counts a past session's prompts, replies, tokens (`Harness.token_usage`) and bytes for History's right panel, and `read_conversation` gives its main conversation, oldest first across its files, for its tab (`GET /history/{id}/conversation`). A session's file routes (`/sessions/{id}/files`, `changes`, `memory`, `transcripts`, and the File viewer's) also take a past session's History ID (`Context.session_row`, `api.session`), so its right panel shows its Files as a live session's does.

### 4.2 Session records (`core/records.py`)

One JSON file, `~/.agentop/state/sessions.json`, keyed by tmux session name, under one lock (`state/sessions.lock`). Every record has its `project` (`default` when none is given); a closed project's records are kept, and listed only with `load(closed=True)`. A start records the tool, the session's `work_dir`, the agent's pid and start time, and the tool's session ID when it is known at launch; the store adds the ID and AI title once it sees them, so History (`core/history.py`) can list and resume it after it ends. Ended sessions are kept by count: the newest 100 for `default` and 50 for each other project. `readonly` and `counted` are stored for ops, which acts on them: a `readonly` session, such as a dialogue's agent, has a terminal that is always read-only (section 6), and neither `agentop send` nor the input bar types into it (`ops.accepts_prompts`); one not `counted` takes no place in `max_active_sessions`. The files from before, each project's `.project/sessions.json` and the unversioned `state/sessions.json` from before projects, are moved in on first use (`sessions.json.migrated` is left), with `cwd` becoming `work_dir`.

A write never saves over a record file it can't read: one that isn't valid JSON is moved aside to `sessions.json.corrupt-<time>` and the write fails once, so the next starts a new one; a read error fails the write and leaves the file. `plugins.json` and Memory's `state.json` are moved aside the same way. All of them are written with `jsonfile.write_json_atomic` (fsync, then rename).

### 4.3 Ops (`ops.py`)

Business logic layer called by both the service and `agentop/cli.py`. It returns the typed results of `agentop.core` (`core/models.py`) and raises `OpsError` (`StartFailed` for a start, with the tmux session kept to show the error) instead of returning error dicts:

| Function | What it does |
|----------|-------------|
| `get_sessions()` | `Sessions.list()` as rows, with their records' fields and tool metadata; a session whose metadata can't be read has `meta_failed` instead |
| `start()` | Launch an agent via its Harness's `start_session()`, and record it |
| `stop()` | Ctrl-C, /exit, then the tmux session (`core/session.py`'s `stop_agent`) |
| `find_session()` | The one live session a name means, ignoring case and the `-<suffix>` (`deploy` is `Deploy-2953204`) |
| `send()` | Type a prompt into a managed session through `core.Agent.send_message` (`agentop send`, in its own process) |
| `clear()` | A fresh conversation, through `core.Agent.clear` (`agentop clear`, `POST /sessions/{id}/clear`) |
| `resume_session()` | Resume via the Harness's `resume_session()` |

## 5 Dialogues (a plugin)

See [0_12_02_dialogue.md](0_12_02_dialogue.md) for full detail. The plugin is `src/agentop/plugins/dialogue/`, and its UI is `ui/src/plugins/dialogue/`. With both folders deleted the core and its tests run as before.

| Module | Role |
|--------|------|
| `__init__.py` | `register(api)`: the routes under `/api/v3/plugin/dialogue/`, and stopping running dialogues when the plugin is turned off (`api.on_disable`) |
| `cli.py` | `agentop dialogue start / list / stop / remove`, loaded by the CLI through `register_cli` |
| `model.py` | `Dialogue` and `DialogueMeta` (persisted to `~/.agentop/projects/<name>/`, a project of the plugin's) |
| `orchestrator.py` | `DialogueOrchestrator` thread: the relay loop |
| `parser.py` | `ResponseParser`: extracts BEGIN/END blocks from scrollback |
| `status.py` | `DialogueStatus` and `ReceiveStatus` enums |
| `scenarios/` | TOML scenario files and reader |
| `ops.py` | `start_dialogue()`, `list_dialogues()`, `stop_dialogue()`, `stop_running()`, `remove_dialogue()` |
| `runner.py` | The orchestrator process, `python -m agentop.plugins.dialogue.runner <id>`, started by `ops.start_dialogue()` |

The orchestrator is its own process, not part of the service. It survives service restarts and reconnects to the attention status feed; turn completion waits while the service or attention plugin is unavailable. Its agents are ordinary managed sessions started through `ops.start`, and it drives them with the core's `AgentInstance` and `Actor`.

## 6 Web layer

`/api/v3` (`service/v3/`, [0_09_api.md](0_09_api.md)) has a folder per area: `auth`, `conn`, `core`, `ops`, `plugin`, and `ui` for what only the app needs (`ui/dirs`, `ui/layout`, `ui/sessions`). `agentop/api.py` assembles the service: `/api/v3` (`create_api`; each handler gets the `Context` as a FastAPI dependency), plugin routes under `/api/v3/plugin/<id>/`, and the built app (`webdist/` at the repository's root) at `/`. Requests to `/app/...`, where the app was until 2026-11-14, are redirected there with a relative address, so it also works behind a proxy's path prefix. Every route except `/conn/health`, `/auth/methods` and a login plugin's public routes needs a client's token; the service token only signs a client in, at `POST /auth` (`service/v3/common/auth.py`, [0_06_security.md 1](0_06_security.md#1-rules)). `service/v3/common/instance.py` is the service instance: its `Config` (`config.toml`), its `Identity` (`service.json`: name, instance ID and service token) and the `Instance` holding both with what it knows about itself (version, start commit, tools); the `Context` holds that one `Instance`. The core's `SessionTracker` keeps the session list, refreshed by a background scan, and publishes changes as core events; `service/v3/common/stream.py` (`SessionStream`) publishes them, by topic (`service/v3/common/events.py`), to the events WebSocket's subscribers and to plugins ([0_00_design.md 4.3](0_00_design.md#43-sessiontracker-and-sessionstream)). The terminal is a `tmux attach-session` bridged over a WebSocket PTY (`service/v3/core/terminal.py`). With `readonly=true`, or for a `readonly` session, it attaches with `-f read-only,ignore-size`, drops what the client sends, and takes the window's size, which it tells the client in a `{"type": "size"}` frame; the terminal then scales its font to show the whole window.

## 7 UI layer

`ui/` is one React app for both clients. `ui/src/api/` is the client generated from the service's OpenAPI schema; `store.ts` (Zustand) holds each connection's state, fed by the events socket; `src/terminal/TerminalView.tsx` is the only code that imports xterm.

### Platform layer

`ui/src/platform/` is the only place the two shells differ (`web.ts`, `tauri.ts`):

```ts
interface Platform {
  kind: "web" | "desktop"
  loadConnections(), saveConnections(…)           // saved list; tokens in the keychain or localStorage
  defaultConnection(): Promise<Connection | null>  // the service that served the page
  loadActiveId(), saveActiveId(…)
  copyText(text: string): Promise<void>
  checkAppUpdate?(release)                         // desktop: agentop in place, or a new app (design 7.4)
  startService?()                                  // desktop: this computer's service (design 7.2)
  openUrl?(url)                                    // desktop: the release page, in the browser
}
```

Everything else is shared, and nothing outside this directory imports `@tauri-apps/*`.

### Command palette

`ui/src/palette/`: `entries.ts` gathers what there is from the store and the plugins, `search.ts` orders it, `Palette.tsx` draws it, `go.ts` goes to a choice on any service, and `open.ts` keeps the keyboard's place. What a button and an entry both run is in `sessionActions.ts` and `layoutActions.ts`. How it behaves is in [0_10_ui.md](0_10_ui.md#command-palette).

### Saved layouts

`ui/src/snapshots/` holds [saved layouts](0_10_ui.md#saved-layouts): `format.ts` (the stored fields, limits and reader), `storage.ts` (`localStorage`, under one lock for all windows), `capture.ts` (the app as it stands), `look.ts` (what the services say), `plan.ts` (from a layout and that, what would happen; it asks nothing), `restore.ts` (Restore and Undo) and `LayoutsDialog.tsx`. All requests come first. Then the store changes in one step, `applyWorkspace`; `readWorkspace` reads the same shape for Undo.

### Middle-panel tabs

The layout, its names and its keys are in [0_10_ui.md](0_10_ui.md). The middle panel holds a left area and a right area of tabs (`ui/src/tabs.ts`, pure functions over a `Layout` of `left`, `right` and the active area, kept in `store.ts`: a project feature's per connection and project, loaded from and saved to the project's `layout.json` by `layoutfile.ts`; any other feature's per connection and feature in `localStorage`, where the older `{groups}` shape is read as left then right). A tab shows a buffer: a session's terminal, a file through the enabled `file-viewer` plugin, a past session, Status, or a plugin's view. Every tab is opened with `openTab(content, area, mode)`: from the left panel in the left area, from the right panel in the right area, from inside a buffer in its own area (`useArea()` in `Workbench.tsx`), the area made when it isn't there. A tab already open in either area is shown where it is, except with `also` (a row's "Open in the right area"). The active area's tab decides the session in the right panel; a past session's tab shows it there (Details, Transcript, Files) and its conversation as a chat in the buffer, with Resume and Delete in the buffer's bar. Closing a session closes its tabs. The layout keys are read in one capture-phase listener in `App.tsx` (`hotkeys.ts`), ahead of the terminal, which lets them through (`TerminalView.tsx`). The boundaries between the panels and between the areas are `Splitter`s (`components/Splitter.tsx`) in `App.tsx` and `Workbench.tsx`; their bounds and how the side panels fit a narrow window are in `sizes.ts`, and the widths set are kept with the layout (`widthsOf`, `splitOf`, `setPanelWidth` and `setSplit` in `store.ts`).

The right panel lists the working directory (Files) and, as a second tab named after the tool, the notes the agent tool keeps for the session's project, from the Files plugin's `GET /api/v3/plugin/files/list?source=memory` (`Harness.memory_folder()`). Only Claude Code keeps them as files for each project: `~/.claude/projects/<folder>/memory/`, where `<folder>` is the one holding the session's log, or before the first log the one named after the working directory with every character other than a letter or digit made `-`. The rest of that folder is the project's logs, not shown. Codex keeps its memories for all projects together (`~/.codex/memories/` and a database) and antigravity as protobuf, so neither has the tab. The agent tool's own log files for the session are listed by the File viewer plugin's `GET /api/v3/plugin/viewer/transcripts` (from `Harness.transcript_files()`), which the panel no longer shows. Only files in the working directory, the memory folder, or that list can be read, through the File viewer plugin's route. Changes above it is a plugin (`plugins/changes/`). A file from its list opens as its diff, from the viewer's `/diff` route (`files.git_diff`: in the repository named, one stage of the file or `git diff HEAD`, with no external diff or textconv, an untracked file as wholly added), drawn by `viewer/diff.ts`. The viewer draws a Markdown file in the browser (`ui/src/plugins/viewer/Markdown.tsx`, react-markdown with GitHub's extensions, its HTML cleaned by rehype-sanitize's GitHub list), loaded only when one is opened. The images it names come from the plugin's `/image` route as data, since an `<img>` can't carry the token, and a link to a file beside it opens that file in a tab (`viewer/paths.ts`).

