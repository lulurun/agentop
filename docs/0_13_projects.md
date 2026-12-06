# Projects

A project is a group of sessions that share one root folder. That is all the core knows about it: it keeps the folder, the session list and the layout, and runs every project's sessions on the same code. How a project's work is driven is up to its **type**. Sessions, the default type, is driven by hand. Relay, a plugin, is driven by agents that pursue a plan the owner approved. More types may come. Where projects sit in agentop is in [0_00_design.md section 13](0_00_design.md#13-projects).

## 1 Project types

| Type | Owner | Shown in | Who drives the work |
|------|-------|----------|---------------------|
| Sessions (the `default` project) | core | Sessions | The owner, one session at a time |
| Relay | `relay` plugin | Relay | Paxton plans with the owner; Fox carries out the approved plan through Worker sessions |
| Dialogue | `dialogue` plugin | Dialogues | Two agents talking to each other, with a minimal Host to set them up ([0_12_02_dialogue.md](0_12_02_dialogue.md)) |

All types run on the same core: one session store, registry, start, resume and stop, and the same API, keyed by project. A type adds its own commands, instructions, prompts and UI on top; it never forks the core's session handling. The project's `owner` (in `.project/project.json`) says which type it is.

**Sessions is the manual type.** It is the owner's own way of working: on-demand, occasional, unsure development or investigation, random tasks the owner drives themselves ([design 12.1](0_00_design.md#121-core-and-plugins)). The owner starts each session from its first prompt in the start buffer ([0_04_start.md](0_04_start.md)), reads what it did, and decides what comes next. Nothing routes between sessions on its own.

**Relay is the planned, agent-driven type.** It is an experiment in orchestrating several agents over a larger scope of work, so that agents run longer and make more of the decisions, and the owner is asked only for what only they can decide. The owner agrees a direction and a plan with Paxton; Fox then pursues that plan, dispatching Worker sessions and checking each result against its acceptance criteria, until the work is done or the owner is really needed (section 6).

## 2 The project and its folder

- A project is `~/.agentop/projects/<name>/`. The name is its folder's name: lowercase letters, digits, `-` and `_`, unique on the machine, never renamed (sessions' working directories and transcripts point at the folder).
- The folder holds the whole project: briefs, requirements, plans, notes, results and hand-over files at its top level, and source repositories under `<project>/code/<source-tree>`.
- agentop's own record of it is in `<project>/.project/`: `project.json` (owner, created, and the type's optional `settings`), `sessions.json` (its sessions, section 3) and `layout.json` (how the app shows it: tabs and panels, [0_10_ui.md](0_10_ui.md#project-layouts)). Agents don't edit these; they read them through `agentop project show`. The owner may edit `layout.json` by hand. A type keeps its own records beside them (Relay's are in section 6.8).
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

A dialogue's agents A and B are `readonly` and not `counted`. Relay guards input differently (section 6.10).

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

## 6 Relay

Relay is the `relay` plugin, off by default. A Relay project has two role sessions and any number of Workers:

- **Paxton** is the owner's planning partner. It talks with the owner, turns their requirements into a direction and a plan of milestones and actions, each action with a goal and acceptance criteria, and records the owner's approvals. It controls the run (start, pause, resume, close) on the owner's authority, and answers the decisions Fox raises after asking the owner. It never implements the plan itself.
- **Fox** is the executor. It works only on the approved plan, within the run controls: it picks the next eligible action, starts a Worker for it with the goal, criteria and an artifact path, checks the Worker's report against every criterion, and accepts, rejects or fails it. It keeps going until the plan is done or progress really needs a dependency or the owner.
- **Workers** are ordinary sessions in the project, one per task, started by Fox through Relay. Each reports once its artifact is written, and is stopped once its task is decided.

The owner talks to Paxton. Fox and the Workers are visible and inspectable, but driven through Relay's records, not by hand (section 6.10).

### 6.1 Pursuit philosophy

This section is the fixed standard Relay's agents are evaluated against, Fox above all. The skills, records and checks (6.2 onwards) are how Relay currently tries to meet it, and may change; this does not.

The executor's primary job is **pursuit**: proactively choose and take the next best available action toward the project's objective, observe the evidence, and choose again. In an ambiguous situation it investigates, runs a bounded reversible experiment, or asks another session for a focused recommendation instead of returning every uncertainty to the owner. It continues until the objective is achieved or a real terminal condition requires the owner, new authority, a risk decision, or an external-state change.

Pursuit quality and LLM result quality are different axes. A stronger agent pursues more useful next-best actions; a weaker one stops, waits, or escalates prematurely. A good result can come from a capable LLM or luck even when coordination was passive. A poor result can occur after reasonable pursuit of an uncertain path. So Relay asks its roles for **effort and pursuit**, and the underlying LLM for **result quality**. Over many decisions, capable models should convert good pursuit into good results more often, but one outcome does not retrospectively define the quality of the pursuit.

"More pursuit" does not mean more sessions, prompts, retries, or process. It means more useful progress: selecting actions by expected value, containing risk, checking evidence, learning, and continuing. Pursuit ends when the objective is met, a material human decision or new permission is required, a safety boundary is reached, or no remaining action has reasonable expected value.

**Deciding under ambiguity.** The agent uses the context it has and investigates when that is useful. It makes informed assumptions that keep work moving, rather than returning uncertainty to the owner because no instruction prescribes one exact path. Inspecting the project and repository, running safe read-only checks, testing a reversible hypothesis, and asking another session for a focused expert recommendation all reduce uncertainty; none is a reason to hand the decision itself away. It asks the owner when missing input would materially change product intent, authority, external effects, destructive scope, or an expensive or hard-to-reverse outcome; otherwise it chooses the likely-good path, contains its risk, and verifies it.

**Evaluating pursuit.** By its quality and persistence, not by one result. A lucky result does not excuse passive coordination, and an unlucky result does not erase strong pursuit based on the evidence available at the time. For each stretch of work, ask whether the agent:

1. kept the objective in view;
2. recognized the uncertainty;
3. chose reasonably from the information available at the time;
4. bounded the risk;
5. checked the evidence;
6. learned from what happened;
7. and continued, stopping only for a real terminal condition.

Effort and LLM result quality are judged separately. Written guidance alone gave uneven results (agents ended turns with a summary and waited when the next action was clear), so Relay checks what can be checked in its commands, and counts the rest (`metrics`, section 6.7).

### 6.2 Direction, plan and approval

Paxton keeps the plan through Relay's commands, not only in chat:

- `plan draft save --base REV --file FILE` saves a private JSON draft against the current approved revision (`none` before the first). The document has `schema_version: 1`, a `direction`, and `milestones`; each milestone has a title and actions with a title, goal and acceptance criteria. Revisions keep existing IDs; new milestones and actions omit `id`, and optional `key` names let `depends_on` reference new actions. Relay allocates IDs and returns the mapping. `plan show --draft` shows it, for Paxton and the owner to review.
- After the owner's explicit approval, `plan publish --draft ID --expect REV --change KIND --approval TEXT --request-id ID` publishes it. The kinds are `initial` (the first), `append`, `revise` and `direction`. A changed goal is a direction change and starts a new generation `P{N}`; additions to the same goal are append or revise. Use `plan show --revision REV --json` for the editable document of a later revision.
- `approved_revision` is the latest owner-approved plan; `executing_revision` is what Fox may execute; `queued_revision` waits for safe adoption. Publishing does not by itself change what Fox executes: an open task keeps its original revision and criteria, and a new direction waits for prior work to drain.

### 6.3 The run

`run start` starts Fox on the latest `approved_revision`; `run resume` continues a paused or blocked run on it. `run pause` stops new dispatch and keeps in-flight work inspectable. `run close`, which takes priority over every other request, makes Fox drain existing tasks (accept or fail, never reject or start new work) and record partial effects; once drained, Fox's `yield done` closes the run without unrelated milestone or review requirements. Each control names the executing revision (or the approved one when none executes), a reason and a request ID.

Answering a decision does not resume a blocked run: Paxton resumes it when the owner authorizes it and the cause is resolved.

### 6.4 Tasks and Workers

- `task recommend --tier T` ranks the installed tools and models by quota ([0_04_start.md 4.3](0_04_start.md#43-relays-recommend)); `agents` lists them.
- `task start` dispatches one eligible action of `executing_revision`, once its dependencies and the run controls allow it. The Worker's brief holds the goal, the acceptance criteria, the artifact's absolute path, and how to report. Fox sequences tasks that edit the same shared checkout rather than overlapping their writes.
- **Result names.** Results are named for their action, `P{N}_M{m}A{a}_` (`results/P7_M1A4_action-results.md`), so they can be found under it later; a retry never writes over an earlier result.
- The Worker ends with `task report --task TASK --round N --summary TEXT --request-id ID`, refused while the artifact is missing.
- Fox decides each report by its exact ID: `task accept TASK --report REPORT --checked TEXT` with what it verified, `task reject TASK --report REPORT --feedback TEXT` naming the failed criterion and the correction needed, or `task fail TASK --note TEXT`, keeping partial effects and the next step. There are at most three rounds, the first report included; at exhaustion Fox fails the task and asks Paxton to replan or raise a decision, never cycling new Workers to evade the budget. A report alone is not success.
- Acceptance and terminal failure queue the Worker's cleanup after Relay commits the decision; `task reject` keeps the Worker for its correction. The former `--keep` flags are refused. Cleanup checks the terminal task, the project, the managed process generation and the original tmux pane, and succeeds only with evidence that the process exited and the tmux session is gone. Unavailable inventory, failed stops and unverifiable launches stay visible in `task show TASK`, `status` and `reconcile`, and are retried against the saved identity; `reconcile --retry CLEANUP_ID --reason TEXT` asks for an immediate recheck after inspection.
- `note --done --evidence FILE` records work done without a task.

### 6.5 Yields and decisions

Every Fox turn that waits, escalates or finishes ends with a yield, which records a recovery checkpoint and writes `NEXT.md`. Each needs `--revision`, `--next` (what Fox does next and why) and `--request-id`; `--concerns TEXT` records unresolved concerns.

| Kind | Use when | Also needs |
|------|----------|------------|
| `waiting` | Pending tasks, a revision transition, pause or close, or an owner decision. Decide waiting reports first | |
| `owner` | Paxton needs an owner decision | `--question`, `--recommend`, `--default`; `--action` to scope it, `--meanwhile` for independent work |
| `blocked` | A real obstacle prevents progress; a running run becomes blocked until Paxton resumes it | `--need`, `--tried` |
| `done` | No open tasks, milestones closed, transitions and decisions resolved | `--evidence` |

An `owner` yield becomes a decision: Paxton reads it with `decision show`, asks the owner, and records the answer with `decision answer`. Paxton never invents approval. Owner decisions, blockers and run completions also reach Paxton's `inbox list`.

`milestone close` closes a milestone with its summary.

### 6.6 Recovery and the context clear

Current Relay records govern execution. Accepting a verified report or recording `note --done` saves the completion, the pinned criteria, evidence fingerprints and a recovery checkpoint. `recovery` computes the current head from the executing revision, run controls, open work, decisions and recorded outcomes; `recovery --events` pages through execution references (`--after`, `--limit`). Detail is read with `plan show --revision REV --action ACTION`, `execution show --event ID`, `task show TASK` and `decision show QUESTION`. `reconcile` rechecks queued work on demand.

**The context clear** has one purpose: fewer tokens while completing a project. It is an optional optimization, never an execution requirement.

1. **Fox only.** Relay clears only the registered Fox session, never Paxton or Workers.
2. **Progress first.** Fox's progress, evidence and next step are in durable records before any attempt.
3. **Ability restored.** After a clear, Fox reads `FOX_SKILL.md` completely, then recovers the plan, run controls, tasks and next step from the records.

Relay schedules the attempt when Fox accepts a verified report or records a direct completion. After that same Fox turn ends, it checks the pinned process, pane, attachments and an empty prompt before typing `/clear`; a superseded or unsafe opportunity passes without a write. Relay and its agents never monitor, verify, retry or acknowledge whether a clear worked: there is no receipt, alert or repair workflow. Dispatch, review, acceptance, plan adoption, prompt delivery and completion never wait for a clear. A missing or failed clear changes only token usage; the human judges whether it works. Every continuation prompt tells Fox to reread `FOX_SKILL.md` and recover the records, whether or not it was cleared. Historical clear diagnostics are under `recovery --reset ID`; they are passive history, never prerequisites.

**Request IDs.** Every mutation that takes `--request-id` uses one per operation. Repeating the same ID with the identical payload returns the recorded result; a new ID is a new operation, never a replay of uncertain effects. A recorded command result does not prove its prompt was delivered: delivery and receipts are inspected separately. After checking that an ordinary brief or wake did not reach its session, Fox or the owner can retry it with `reconcile --retry EVENT --reason TEXT`. A launch that may already have run needs its effects inspected before the task is resolved.

Relay can wake an idle Fox after recorded progress or delayed revision adoption. The service's Relay loop reconciles pending deliveries, cleanups and projections every two seconds.

### 6.7 Fox metrics

`metrics --project NAME [--revision REV] [--action ID] [--json]` reports two things about Fox: its pursuit, and its recorded token usage for completed actions. Neither is stored as a report: both are computed from the records each time, so they are never stale. There is no review step, and `yield done` doesn't wait for one.

**Pursuit** (`pursuit` in JSON), over the whole project, from `.project/events.jsonl` and `tasks.json`: stops by kind (`done`, `waiting`, `owner`, `blocked`), the share handed to the owner and the share blocked, tasks opened, accepted, failed and open, the share accepted in round 1 and how many tasks took 1, 2 or 3 rounds, the median time from brief to report, blocked reports, and tasks waiting over two hours for a report. They count pursuit, the countable part of 6.1, not result quality; a high owner share or a low round-1 share is what to look into first.

**Measured usage.** Codex reports cumulative input including cache reads and writes. Relay differences successive counters and subtracts explicit cache reads and writes to derive uncached input when both are present. It checks available last-request counters against the differences, ignores duplicate counters, and rebases on decreases without counting the crossing sample. A fresh stream's first counters need matching last-request counters before they count. A cumulative difference without corroborating request input counts as interval usage only when both counter timestamps fall inside the measurement window. Claude reports uncached input, cache read and cache creation separately; Relay combines the three for total request input when all are measured, and counts one assistant message ID once, keeping the latest fields across streamed copies.

Only Fox's primary transcript contributes, and no sample counts twice. A provider-reported zero is measured; a field with no observations is `null` in JSON and "unavailable" in text. Missing transcript data does not affect execution. Observations follow the local transcript format and can omit reasoning, internal retries or provider-side work; cache reads and writes have different economics, and billing and quota can use accounting outside the transcript. Usage does not establish actual token, billing or quota savings from clearing.

### 6.8 Records and guidance files

In the project folder:

- `.project/relay.json` (under `.project/relay.lock`): Relay's state: role sessions and their tool and model, plans and drafts, run state, deliveries, request results, inbox, decisions and Fox's token ledger.
- `.project/tasks.json` and `.project/events.jsonl`: the task and event record.
- `track/<N>/DIRECTION.md`, `PLAN.md`, `EXECUTION_M<m>.md`, `NEXT.md`: a Markdown projection of the records for people and the Progress Viewer, written only by Relay. Older generations are never written again.
- `results/`: the Workers' artifacts, named for their actions.
- `.project/relay-instructions.json`: the installed guidance's fingerprint (below).

**Guidance.** Each Relay project has four generated files: `AGENTS.md`, `CLAUDE.md` (which imports it), `PAXTON_SKILL.md` and `FOX_SKILL.md`. `AGENTS.md` holds both role skills in full, in conditional sections, so a tool that reloads it after `/clear` or compaction still has them. Agents must not edit these files (an instruction, not a filesystem permission). References in them are relative to the project root, so a copied project isn't bound to an old path.

`PROJECT_GUIDE.md` is the editable project memory. Paxton and Fox read it at startup, reopening, after `/clear` or compaction, and before acting on a new request, and keep durable project rules, preferences and habits there; Paxton also keeps owner corrections, useful findings and reminders worth keeping. Approvals, plans, task evidence and run controls stay in Relay's records. If it is missing at an installation check, agentop writes an empty template; it cannot recover lost memory.

Initialization, reopening and service startup compare `.project/relay-instructions.json`, the SHA-256 of the packaged four-file bundle, with the shipped one. A new project or a changed bundle installs the guidance once; an unchanged bundle never rewrites it, and the two-second loop never installs. Edited or missing generated files with the same fingerprint are left alone: restore them from a backup. On an upgrade, text outside the old managed blocks in `AGENTS.md` and `CLAUDE.md` is appended to `PROJECT_GUIDE.md`, labelled with its source, before the files are replaced; the manifest is written last, so a retried installation doesn't append it twice. Unreadable manifests or malformed markers stop the installation without overwriting anything.

**Roles.** Before every request the agent runs `agentop relay status --json`; its `current_role` names the exact registered Paxton or Fox session. A Worker, an outside caller or an unrelated session gets `null`, even with the same display name, and follows only its own task. New and resumed role sessions get their skill in their first prompt. This supplies the guidance but cannot certify that a model read or followed it.

### 6.9 Creating, closing and reopening

- **Creating.** `agentop relay create NAME --paxton-tool TOOL [--paxton-model M] --fox-tool TOOL [--fox-model M]`, or New project in the app (`POST /projects`). Relay writes the project with the chosen tools and models as its `settings`, installs the guidance, and starts Paxton only. Fox starts with the first `run start`. The models come from the same catalogue as Sessions ([0_04_start.md 4.1](0_04_start.md#41-the-catalogue)): only the models each CLI listed, or the configured default. Creating again with the same settings recovers Paxton.
- **Closing** is the run's close (6.3): once drained, the project's run state is `closed` and it leaves the open list. Files, records and sessions' history are kept.
- **Reopening.** The New project page lists closed Relay projects with Reopen (`POST /projects/{name}/reopen`). It uses the saved selections, resumes Paxton when it can, and returns the run to idle: Fox and execution start again only through the run controls. Files, plans, task records, conversations and uncertain Fox boundaries are kept; pending messages from the closed run are superseded. A still-running Paxton gets one recovery prompt carrying its skill, through the normal draft and busy guards; a stopped one gets its normal resume orientation.

### 6.10 Human input

Talk to Paxton for new requests. Fox's input bar starts locked; its explicit unlock switch is for when direct input is really needed, and it should be relocked afterwards. Workers stay locked. These guards don't interrupt Relay's own deliveries, reports or recovery. Existing role and Worker sessions receive the policy when the service starts or reconciles Relay.

### 6.11 Commands

All under `agentop relay`. Each scoped command takes `--project NAME` from outside a managed session and infers it inside one; `--json` gives record IDs and delivery states.

| Session | Commands |
|---|---|
| Owner | `agents`, `create`, `status`, `inbox list`, `inbox ack`, `metrics` |
| Paxton | `plan draft save`, `plan show [--draft]`, `plan publish`, `run start\|pause\|resume\|close`, `decision show`, `decision answer`, `inbox list` |
| Fox | `recovery`, `task recommend`, `task start`, `task list`, `task show`, `task accept\|reject\|fail`, `note`, `milestone close`, `execution show`, `yield done\|waiting\|owner\|blocked`, `reconcile` |
| Worker | `task report` |

Each command's `--help` lists its fields.

### 6.12 Routes and the app

Under `/api/v3/plugin/relay/`, for the app; agents use the CLI.

| Route | |
|---|---|
| `GET /agents` | Installed tools and their models, for the New project form |
| `GET /projects`, `GET /projects/closed` | Open and closed Relay projects |
| `POST /projects` | Create: `{name, paxton: {tool, model}, fox: {tool, model}}` |
| `POST /projects/{name}/reopen` | Reopen a closed one |
| `GET /projects/{name}/status` | Run state, unread inbox, each role's tool and model |
| `GET /projects/{name}/progress[?generation=N]` | The Progress Viewer's data; never writes or wakes anything |

The **Relay** feature:

- **Left panel**: Relay (New project, then the list, the chosen one highlighted; choosing one shows its tabs and panels as they were left, from its `layout.json`), then the chosen project's Active sessions and History. There is no New session: Fox starts the Workers. **New project** opens a buffer in the left area: a name, Paxton's and Fox's tools and models, Create; below it, the closed projects with Reopen. Made, the project opens with its Paxton tab active.
- **Middle panel**: each project has two fixed tabs that can't be closed or moved: **Paxton: <name>** in the left area and **Progress: <name>** in the right. The Paxton tab is keyed by the project, not a session: it shows the newest running or starting Paxton's terminal, and with none says that none is running and starts none; browsing never starts a session.
- **Right panel**: Details, as in Sessions, then a Relay section with the run state, unread inbox and each role's tool and model.
- **Progress Viewer**: one direction of the track at a time (the current one, or one picked under Direction), its `DIRECTION.md` and `PLAN.md` drawn as Markdown, then **Executions**: each action of the plan, with its active tasks, its completed ones newest first, its result files and its notes. Actions with an active task come first, then the others by their newest completion. Each task opens to its input, output by round, and evaluation. An action's result files are the artifacts its tasks named, then the entries of `results/` whose names start with exactly its `P{N}_M{m}A{a}_`, compared digit for digit (`M1A1` never takes `M1A10`'s files). A name opens the file in a file tab beside the viewer. Records it can't read are listed and skipped; files whose real path is outside the project folder, or in `.project/`, are never read. `results/` is scanned up to 5000 entries and an action lists up to 200 results.

## 7 Open questions

- Whether to judge transcripts too (an LLM reading the turns that ended `owner` or `blocked`, and saying whether they were needed), beyond what `metrics` counts, and how to show the numbers' trend (per milestone or per revision).
- How to migrate a project of the former Projects or Project Relay plugins into Relay: not supported now; to be designed against a real project.
- Which further project types are worth trying, and what the core should offer them beyond a folder, sessions and a layout.
