# Projects

A project is a group of sessions that share one root folder. That is all the core knows about it: it keeps the folder, the session list and the layout, and runs every project's sessions on the same code. How a project's work is driven is up to its **type**. Sessions, the default type, is driven by hand. Relay, a plugin, is driven by agents that pursue a plan the owner approved. More types may come. Where projects sit in agentop is in [0_00_design.md section 13](0_00_design.md#13-projects).

## 1 Project types

| Type | Owner | Shown in | Who drives the work |
|------|-------|----------|---------------------|
| Sessions (the `default` project) | core | Sessions | The owner, one session at a time |
| Relay | `relay` plugin | Relay | Paxton plans with the owner; Fox pursues the plan's results through Worker sessions ([0_13_01_relay.md](0_13_01_relay.md)) |
| Dialogue | `dialogue` plugin | Dialogues | Two agents talking to each other, with a minimal Host to set them up ([0_12_02_dialogue.md](0_12_02_dialogue.md)) |

All types run on the same core: one session store, registry, start, resume and stop, and the same API, keyed by project. A type adds its own commands, instructions, prompts and UI on top; it never forks the core's session handling. The project's `owner` (in `.project/project.json`) says which type it is.

**Sessions is the manual type.** It is the owner's own way of working: on-demand, occasional, unsure development or investigation, random tasks the owner drives themselves ([design 12.1](0_00_design.md#121-core-and-plugins)). The owner starts each session (`agentop start`), reads what it did, and decides what comes next. Nothing routes between sessions on its own.

**Relay is the planned, agent-driven type.** It is for larger work with a clear goal, where agents run longer and make more of the decisions. The owner agrees a direction and a plan with Paxton; Fox then has Workers carry it out and pushes them until the results are good enough. Its philosophy, design, commands and tests are in [0_13_01_relay.md](0_13_01_relay.md).

## 2 The project and its folder

- A project is `~/.agentop/projects/<name>/`. The name is its folder's name: lowercase letters, digits, `-` and `_`, unique on the machine, never renamed (sessions' working directories and transcripts point at the folder).
- The folder holds the whole project: briefs, requirements, plans, notes, results and hand-over files at its top level, and source repositories under `<project>/code/<source-tree>`.
- agentop's own record of it is in `<project>/.project/`: `project.json` (owner, created, and the type's optional `settings`), `sessions.json` (its sessions, section 3) and `layout.json` (how the app shows it: tabs and panels, [0_10_ui.md](0_10_ui.md#project-layouts)). Agents don't edit these; they read them through `agentop project show`. The owner may edit `layout.json` by hand. A type keeps its own records beside them ([Relay's](0_13_01_relay.md#9-records-and-guidance-files)).
- `default` is made, folder and `.project/` only, the first time one of its sessions is recorded.
- `agentop project create | close` make and close a core project, with no type; a typed project is created and closed by its type's own commands, and the core commands refuse it. Closing stops its sessions and drops `project.json`; the folder is kept. `default` can't be closed.
- A plugin lists and changes only the projects it owns. No plugin changes `default`.

## 3 Sessions in a project

- A session's name is unique within its project only, so every project can have `dev`, `deploy` and `docs`. Its tmux name keeps agentop's random suffix (`dev-k3x9q2`) so it is unique on the machine; the project's `sessions.json` maps one to the other. The CLI and `agentop send` call a session `<project>/<name>`; the API keeps the tmux name as a session's ID.
- Each project has its own Active sessions and History. Starting, resuming and stopping a session act in its project.
- **Resuming keeps the name.** A session from History comes back as it was, the same record under the same name. If a running session in the project has taken the name meanwhile, Resume says so and asks for another name.
- `max_active_sessions` is one limit for the machine.
- Memory and recall are global, across projects.
- A session of a core project other than `default` (one with no type) gets a short header before its first prompt: the project, its folder, its own name, and where code and notes live. A typed project's sessions get their type's own instructions instead. A session working inside the project folder gets no extra writable directory; one started outside it gets the folder through `--add-dir`. Sessions in `default` get neither, and Claude runs there with `--remote-control`.

The plugin starting a session can set two flags on it:

| Flag | Means | Default |
|------|-------|---------|
| `readonly` | Its terminal can only be watched, and `agentop send` refuses it. The plugin still drives it through the core's `Actor` | off |
| `counted` | It takes a place in `max_active_sessions` | on |

A dialogue's agents A and B are `readonly` and not `counted`. Relay guards input differently ([human input](0_13_01_relay.md#human-input)).

## 4 Sending between sessions

`agentop send` knows which tmux session it runs in (`Session.current()`); from that it finds the sender's project.

1. The target is looked up in the sender's project only: `agentop send dev "…"` reaches that project's `dev`.
2. From a shell outside any session, it is `default`; `--project <name>` picks another.
3. Another project's session takes its full name: `agentop send other/dev "…"`.
4. The header is `[agentop send from <project>/<name>]`, so the receiver can answer.
5. A `readonly` session refuses it.

## 5 For plugins

A project type is a plugin. Through the plugin API ([0_12_00_plugins.md](0_12_00_plugins.md#what-registerapi-gets)) and the core modules it:

- makes its projects with `projects.create(name, owner, fresh=…, settings=…)` and lists them with `projects.list_projects(owner)`;
- starts sessions with the core's `ops.start(project=…, readonly=…, counted=…)` and first prompts with `ops.first_prompt`, and hears about them through the session events (`api.on`);
- adds its CLI commands, routes (under `/api/v3/plugin/<id>/`) and UI feature.

The UI: the core's Active sessions and History sections, and its session tabs, take a project, so a type's feature reuses them as they are. A feature marked `projects: true` gets per-project tabs and panels; `fixed` gives each project tabs that can't be closed or moved ([0_10_ui.md](0_10_ui.md#tabs)).

The core's commands work for every project: `agentop project list`, `agentop project show <name>`, `agentop project sessions <name>`, and `agentop start --project <name> --name dev --cwd ~/.agentop/projects/<name>/code/<repo> [--tool claude] [--prompt "…"]` (from inside a session, `--project` defaults to its own).

When a plugin is turned off, its feature, commands and routes go away. Its projects' sessions are stopped, after a warning; their folders are kept, and turning the plugin on again shows them.

## 6 Open questions

- Which further project types are worth trying, and what the core should offer them beyond a folder, sessions and a layout.
