# Projects

Status: the mechanism is built (folders, session lists, the Coordinator's start and resume, routing between sessions), and so are the tools that hold a Projects Coordinator to its pursuit: tasks, stop reasons, idle checks and review (section 4.3). The goal, an intelligent Coordinator, is not reached yet: how well a Coordinator pursues is what section 4.1 asks of it and what the rest of this design serves. What is still open is in section 10. Where projects sit in agentop is in [0_00_design.md section 13](0_00_design.md#13-projects).

## 1 What it is

**The goal** is an intelligent Coordinator: a session that listens to what the owner wants, works out the best approach, and drives agents through agentop's own session operations (start, send, read, stop) until the project is done. The owner states the requirement and makes the decisions only they can make; the Coordinator does the rest of the getting-there. That goal is not reached yet, and it is what projects are for.

So a **project is a goal with a Coordinator pursuing it.** Each project has its own topic: something to build, a question to settle, a dream that is still vague. What sets a project apart from a pile of sessions is that one session, the **Coordinator**, owns the goal. It sums up what the owner wants, decides what to do next, starts the sessions the work needs and routes tasks between them, and reports back. Its job is pursuit: choosing and taking the next best action until the goal is met or the owner is really needed (section 4.1). Talking to the Coordinator is the recommended way, not the only one: every session can be opened and used directly, unless its plugin made it read-only.

**Sessions is the `default` project, the one without a goal.** It is the owner's manual way of working, kept as it was before projects: on-demand, occasional, unsure development or investigation, random tasks the owner drives themselves ([design 12.1](0_00_design.md#121-core-and-plugins)). There the owner is the Coordinator: they start each session from its first prompt in the start buffer ([0_04_start.md](0_04_start.md)), and nothing routes between them.

**What a project looks like.** A project is a group of sessions and a folder they share, the **project folder** (section 2), where the Coordinator keeps the project's brief, plans and decisions, and its source repositories live under `code/`. Every agentop session belongs to exactly one project. Projects are kept apart: a session sees, and sends to, the sessions of its own project; Active sessions and History are per project. Projects are part of the core; plugins make and use their own.

| | `default` | Any other project |
|---|---|---|
| Sessions listed in | Sessions | Projects (or Dialogues), per project |
| Coordinator | None: the owner | Started on creation; may be stopped |
| Sessions started by | The owner, from the start buffer | The Coordinator (`agentop start`); no start buffer |
| Claude `--remote-control` | On | Off |

`default` and other projects run on the same code: one session store, registry, start, resume and stop, and the same API, keyed by project. `projects.has_coordinator` distinguishes the default project; the owner scopes Coordinator lifecycle behavior. In the UI, Projects reuses Sessions' sections, tabs and right panel, without the start buffer.

| Project | Owner | Shown in | Coordinator's job |
|---------|-------|----------|-------------------|
| `default` | core | Sessions | None: the owner starts and runs its sessions |
| One per project of the owner's | `projects` plugin | Projects | Run a project: requirements, plan, routing work |
| One per dialogue | `dialogue` plugin | Dialogues | Design a dialogue, start and stop it, collect what it made |

## 2 The project and its folder

- A project is `~/.agentop/projects/<name>/`. The name is its folder's name: lowercase letters, digits, `-` and `_`, unique on the machine, never renamed (sessions' working directories and transcripts point at the folder).
- The folder holds the whole project. Briefs, requirements, plans, decisions, notes, hand-over files, a dialogue's turns and deliverables live at its top level; source repositories live under `<project>/code/<source-tree>`.
- Source intake is explicit. A repository URL is cloned under `code/`. A local non-repository tree is copied there, initialized as Git, and committed. A local Git repository is copied in full only when its tracked and untracked status is clean; otherwise the Coordinator asks the owner for a fully committed repository. An existing destination is never overwritten.
- agentop's own record of it is in `<project>/.project/`: `project.json` (owner, created, the welcome message), `sessions.json` (its sessions, section 3) and `layout.json` (how the app shows it: tabs and panels, [0_10_ui.md](0_10_ui.md#project-layouts)). Agents don't edit these; they read them through `agentop project show`. The owner may edit `layout.json` by hand.
- **Creating** a project other than `default`, whoever asks for it, always does the same: make the folder and `.project/`, write the Coordinator's `AGENTS.md` and `CLAUDE.md` (section 4), start the Coordinator, and send it the welcome prompt. Creating doesn't open it in the app.
- `default` is made, folder and `.project/` only, the first time one of its sessions is recorded. It gets no instructions and no Coordinator.
- A Projects project's folder also has `track/` (section 4.3), the Coordinator's direction, plan and execution record, whose first direction is written when the Coordinator is first started, and `reviews/`: the reports of `agentop coordinator review` (`<time>.md`), and each `yield owner`'s owner review (`owner-<time>.md`). `.project/` also holds `tasks.json` and `events.jsonl`, the pursuit record.
- **Closing** a project is how one ends, and its Coordinator is the only one who does it. The owner asks in the Coordinator's session; there is no project-list Close button. The Coordinator first runs `agentop coordinator close [--note …]`, recording a durable priority request in `.project/events.jsonl`. No new task starts, including untracked starts from the Coordinator. Existing executions report and are reviewed and accepted or failed normally, updating execution records and PLAN through the existing task commands. Status and prompts after a clear show the close request before ordinary work or a pending direction change. `yield waiting --next …` remains available while reports are awaited, without unrelated track checks; reported results still need a decision.
- Once zero executions are open, the Coordinator runs `agentop coordinator close-project <name> [--note …]`. This also records the priority request if needed. It refuses outside that project's Coordinator session or while any task is open, including a reported but unaccepted task. Unfinished planned work, pending direction changes, milestone summaries, reviews and unrelated readiness warnings do not block closing. Under the same pursuit lock used to open tasks, it appends a dated `closed by …` line to the current direction's `CLOSED.md` (`track/CLOSED.md` without a direction), deletes `.project/project.json`, and records `close.complete`. The project leaves the list before its Coordinator stops last, from a detached process. Files and other sessions are preserved. `default` can't be closed. Status can still read a closed project's track; the registry lists no sessions of a folder without `project.json`.
- The **New project** page lists closed projects with a **Reopen** button. Reopening restores the project to the open list, opens its Coordinator, and preserves its files, track and session history. Close saves the project metadata in `.project/closed.json` so the closed list stays scoped to its plugin. Older Projects folders are recognized by their Coordinator skill.
- Closed Projects also appear in Project Relay’s New project page. **Convert and reopen** migrates one to Relay using the selected Paxton and Fox tools/models, preserving its folder, history and original instructions. See [Migrating closed Projects](0_12_09_project_relay.md#migrating-closed-projects).
- **Loading a closed project again** is creating it again by name (`agentop coordinator create <name>`, or Create in the app): the kept folder is taken as it is, with a new `project.json`, a `reopened by …` line in `CLOSED.md`, and its Coordinator started. The track, `code/`, `AGENTS.md` (only agentop's rules block in it is refreshed) and `.project/` are as they were; tasks still open stay open (their sessions are gone, so the Coordinator fails or restarts them), and the new Coordinator gets the resume prompt rather than the welcome (section 4.3, Track).
- A plugin lists and changes only the projects it owns. No plugin changes `default`.

## 3 Sessions in a project

- A session's name is unique within its project only, so every project can have `dev`, `deploy` and `docs`. Its tmux name keeps agentop's random suffix (`dev-k3x9q2`) so it is unique on the machine; the project's `sessions.json` maps one to the other. The CLI and `agentop send` call a session `<project>/<name>`; the API keeps the tmux name as a session's ID.
- `sessions.json` replaces `~/.agentop/state/sessions.json`, with the same `flock`.
- Each project has its own Active sessions and History. Starting, resuming and stopping a session act in its project.
- **Resuming keeps the name.** A session from History comes back as it was, the same record in `sessions.json` under the same name; agentop no longer adds the date it was last used (`history.resume_name`). If a running session in the project has taken the name meanwhile, Resume says so and asks for another name.
- `max_active_sessions` stays one limit for the machine.
- Agents started outside agentop are no longer shown: **Started elsewhere** goes. Memory still indexes their transcripts.
- Memory and recall stay global, across projects.

The plugin starting a session sets two flags on it:

| Flag | Means | Default |
|------|-------|---------|
| `readonly` | Its terminal can only be watched, and `agentop send` refuses it. The plugin still drives it through the core's `Actor` | off |
| `counted` | It takes a place in `max_active_sessions` | on |

A dialogue's agents A and B are `readonly` and not `counted`; every Coordinator and every other session is neither. With projects keeping sessions apart and these two flags, the session `owner` field goes.

## 4 The Coordinator

- Named `Coordinator` in every project but `default`. It works in the project folder, with the agent tool chosen when the project is created (the app's Project buffer, or `tool` in `POST /api/v2/plugins/projects/projects`); with none chosen, Codex if installed, else Claude, else the first other installed tool. A chosen tool must be installed, checked before anything is written (a kept folder isn't marked reopened, nor a project made, when it isn't).
- In a Projects project it starts only on explicit creation or reopening. A project can remain without a running Coordinator. Listing, viewing, selecting, refreshing, session exit and service startup never start or resume one, and stale start requests are refused when none runs. Creation on a kept closed folder resumes its saved conversation when available and, if a tool was chosen, made with that same tool; a different chosen tool starts a new Coordinator with it, which gets the resume prompt (the track is there), so the choice is never overridden by the last one's tool. Creating on a kept folder whose old Coordinator still runs with another tool is refused. Dialogue Coordinators retain their open-to-resume behavior.
- Its instructions are files in the project folder, written when the project is created: `AGENTS.md` (read by Codex and Antigravity) and `CLAUDE.md` (`@AGENTS.md`). They say it is this project's Coordinator, what the folder is for, how sessions reach each other (section 5), and its owner's part (below). The owner and the Coordinator may edit them afterwards; agentop doesn't overwrite them, with one exception: in a Projects project, AGENTS.md carries the **Coordinator rules**, a block between `<!-- agentop:coordinator-rules … -->` markers that agentop adds, or replaces with the current rules, each time it starts or resumes the Coordinator. The rules are in AGENTS.md rather than only in the skill because the tools reload AGENTS.md on every turn, so they survive compaction, while the skill in the first prompt fades.
- For a project owned by the Projects plugin, agentop keeps `COORDINATOR_SKILL.md` in the project folder and embeds its body in the Coordinator's initial and resume prompts. Root instructions contain only a conditional pointer: the session named `Coordinator` reloads the file after `/clear`; every other session must not load it. The skill is the manual for the rules: the turn loop, the stop reasons with good and bad examples, delegating with `agentop coordinator task`, the track, the project folder and source intake, and the milestone review and context reset. How a Coordinator is judged is in the skill only as a short closing section; the full philosophy stays in section 4.1, the standard any evaluation goes back to. It is outside agentop's globally installed skills bundle and is not loaded into dialogue Coordinators or another project session.
- **Welcome.** Its first prompt asks it to greet the owner, from the owner's side, with "Hi, I'm the Coordinator of this project.", and list what they can ask it as bullets. The owner of the project supplies the list and the instructions' own part:

| Project | "You can ask me to:" |
|---------|------------------------|
| A project | discuss the direction and requirements; work out an execution plan; design; create a new repo; start sessions and assign or schedule tasks to them; sum up where things are. Its last line: you can also talk to each session directly |
| A dialogue | design a dialogue (scenario, brief, agents); start it; stop it; collect what it made and sum it up |

### 4.1 Pursuit philosophy

This section is the fixed standard a Coordinator is evaluated against, for as long as projects exist. The rules, the skill and the tools (4.2, 4.3) are how agentop currently tries to meet it, and may change; this does not.

The Coordinator's primary job is **pursuit**: proactively choose and take the next best available action toward the project's objective, observe the evidence, and choose again. In an ambiguous situation it investigates, runs a bounded reversible experiment, or asks another session for a focused recommendation instead of returning every uncertainty to the owner. It continues until the objective is achieved or a real terminal condition requires the owner, new authority, a risk decision, or an external-state change.

Coordinator quality and LLM result quality are different axes. A stronger Coordinator pursues more useful next-best actions; a weaker one stops, waits, or escalates prematurely. A good result can come from a capable LLM or luck even when coordination was passive. A poor result can occur after reasonable pursuit of an uncertain path. Therefore agentop asks the Coordinator for **effort and pursuit**, and asks the underlying LLM for **result quality**. Over many decisions, capable models should convert good pursuit into good results more often, but one outcome does not retrospectively define the quality of the coordination behavior.

“More pursuit” does not mean more sessions, prompts, retries, or process. It means more useful progress: selecting actions by expected value, containing risk, checking evidence, learning, and continuing. Pursuit ends when the objective is met, a material human decision or new permission is required, a safety boundary is reached, or no remaining action has reasonable expected value.

**Deciding under ambiguity.** The Coordinator uses the context it has and investigates when that is useful. It makes informed assumptions that keep work moving, rather than returning uncertainty to the owner because no instruction prescribes one exact path. Inspecting the project and repository, running safe read-only checks, testing a reversible hypothesis, and asking another session for a focused expert recommendation all reduce uncertainty; none is a reason to hand the decision itself away. The Coordinator integrates the evidence and chooses. It asks the owner when missing input would materially change product intent, authority, external effects, destructive scope, or an expensive or hard-to-reverse outcome; otherwise it chooses the likely-good path, contains its risk, and verifies it.

**Evaluating a Coordinator.** By the quality and persistence of its pursuit:

- **Yes:** a stronger Coordinator pursues more useful next-best actions, keeps making progress under incomplete information, and stops only for a real terminal condition.
- **No:** a Coordinator is not good merely because an answer or implementation happened to be good, nor bad merely because an uncertain attempt produced a bad result. Raw result quality is mainly the capability of the LLM doing the work.

A lucky result does not excuse passive coordination, and an unlucky result does not erase strong pursuit based on the evidence available at the time. Results are feedback for calibration, not hindsight proof that the process was good or bad. For each stretch of work, ask whether the Coordinator:

1. kept the objective in view;
2. recognized the uncertainty;
3. chose reasonably from the information available at the time;
4. bounded the risk;
5. checked the evidence;
6. learned from what happened;
7. and continued, stopping only for a real terminal condition.

Coordinator effort and LLM result quality are reviewed separately.

### 4.2 Why the rules are enforced, not only written

Written guidance gave uneven results. The commonest failure was a passive stop: a Coordinator ended its turn with a summary, or a list of open questions with no recommendation, and waited, when the next action was clear from the objective. The handover contract (goal, criteria, artifact, at most three rounds) was kept when the model remembered it. So the parts that can be checked are checked by agentop's commands, and the rest is measured, so that the owner sees a trend rather than an impression.

### 4.3 Pursuit tools (Projects plugin)

Only a Projects project's Coordinator works under them; a dialogue's does not. Its commands are under `agentop coordinator` ([0_08_cli.md 2c](0_08_cli.md#2c-coordinator-commands-projects-plugin)), the task's session's report included: `agentop coordinator task report`.

**Track** (`<project>/track/`). The Coordinator's record, written by agentop's commands so it doesn't depend on a prompt telling the Coordinator to edit files. It replaces `STATE.md`.

```
track/
  counter.json        # the current direction, the task count per action, the total; the plan's highest numbers
  tasks.jsonl         # one line per task event: open, report, reject, accept, fail
  1/  DIRECTION.md  PLAN.md  EXECUTION_M1.md  EXECUTION_M2.md
  2/  DIRECTION.md  PLAN.md  EXECUTION_M1.md
```

- **Generations.** The current direction is the highest numbered folder (`counter.json` caches it). `agentop coordinator direction new --text -` makes `track/N+1/` with its `DIRECTION.md` and a `PLAN.md` (`--copy-plan`: a copy of the last plan's milestones); files of older directions are never written again, and commands that would write them refuse. It refuses while any task is open. While direction 1 is still the placeholder and no task has run, `direction new` fills it in rather than making a second.
- **Direction change.** A real change of direction is always a new generation, and it waits for the work in flight. `agentop coordinator direction change --text -` adds a milestone `Direction change` before every other, holding one action `Change direction: <first line>  [pending (waits for N open tasks)]`, with the full text under it as `  > ` lines; a second change while one is pending replaces its text, so at most one is pending. While it is pending, `task start` refuses, naming the open tasks it waits for; tasks already running report and are accepted, rejected or failed as usual, and agentop keeps the count in the action's status. When the last open task closes, the accept or fail output says the change is next, and so does every prompt agentop types into the Coordinator (after a clear, and without one); `status` shows it first, with the tasks it waits for; and yield (except `owner`) refuses until it is made. `direction new` without `--text` takes the pending text, and writes the old plan's final state before it makes `track/N+1/`: the change action done, with an execution note; every other action not done or dropped `not done (direction changed to N+1)`; the change milestone done, and every other one not closed `stopped`. An immediate `direction new --text` with nothing pending writes the same final state (`--text` while a change is pending replaces its text). `--copy-plan` copies the plan as it was, without the change milestone. Dropping the change action (`plan action set M5A1 --status dropped --reason …`) withdraws it. Open tasks are never moved into a new plan: they finish under the plan that started them.
- **DIRECTION.md**: `# Direction N`, the date, who decided it, then `## Direction` (what the project pursues now, and what done means), `## Why it changed` and `## Carried forward` (repos and branches, deployed state, the owner's standing constraints, lessons). It may be edited by hand while it is current.
- **Addenda.** Once a direction exists, the owner may add requirements in later conversations. One that changes the goal or what done means, contradicts the direction, or makes most of the plan wrong is a new direction (`direction change`, then `direction new` once the open tasks close); any other is an addendum to the current one: `agentop coordinator direction add --text -` appends `### Addendum k (YYYY-MM-DD HH:MM)` and the text under a `## Addenda` section of the current `DIRECTION.md` (made at the end of the file the first time). k counts up per direction and is never renumbered, even after an addendum is deleted by hand (`counter.json` keeps the highest). It refuses for an older direction (`--direction N`), before the direction has text, and for text with headings of level 1 to 3. `direction show` and `status` print the addenda with the direction. When the Coordinator is unsure which it is, it asks the owner once, with its recommendation. After an addendum, yield (except `owner`) refuses until the plan was changed (`plan milestone add`, `plan action add` or `plan action set`) or the addendum was recorded as needing no change: `direction add --no-plan-change`, with `--text` for a new addendum, or alone for the one that waits. A new direction starts with no addenda and nothing pending.
- **PLAN.md**: milestones `## M{m} <title>  [status]` (planned, in progress, done, dropped; `stopped` in a finished plan), each with its actions `- M{m}A{a} <title>  [status] → <task IDs>` (planned, in progress, waiting on owner, blocked, done, `dropped (reason)`; `pending (…)` for a direction change, `not done (direction changed to N+1)` in a finished plan). Numbers are never reused in a generation: a new milestone or action takes the next free number, even when placed earlier with `--before`; order is the order in the file. The Coordinator writes titles, order and summaries through `plan milestone add`, `plan action add|set`, `plan ask|answer` and `milestone close`; agentop updates the statuses and task links as tasks open (in progress), are accepted (done, when no other task of the action is open), or fail (back to planned). `plan show` prints the open milestones in full and closed ones as a line and their summary (`--all`: the file).
- **Questions for the owner** are actions waiting on the owner, with the question, the recommendation, the default and when it was asked. `yield owner` makes one in the current milestone, or refreshes the open one with the same question and counts `asked N×` (the same after case, spacing and end punctuation, or one containing the other when the shorter is at least half the longer, since a re-ask often drops or adds a lead-in sentence); `plan answer M1A3 "…"` records the answer under it, writes it as an execution note by the owner, and marks it done.
- **Owner reviews.** Each `yield owner` that passes its checks writes a new `reviews/owner-<YYYY-MM-DD-HHMMSS>.md` (`-2`, `-3`… within the same second), holding the plan action and how often it was asked, and the question, recommendation, default and meanwhile. An earlier one is never overwritten, so a re-ask leaves both. It adds an execution note on the action with a relative link, `Owner review: [reviews/owner-….md](../../reviews/owner-….md)`, prints the path, and records it as `review` on the yield event. A refused yield writes nothing. An owner review is not a pursuit review: it logs no `review` event and is skipped when looking for the latest report, so it never makes `yield done`'s review fresh nor asks for a reflection. A project without `track/` gets the file, with no action or link.
- **EXECUTION_M{m}.md**: one entry per task, rewritten by agentop at each of its events: `## P2_M1A2-2  session \`dev\`  claude (Sonnet 5.5)`, opened and closed, rounds, status; Input (the goal, criteria, artifact and the first lines of the brief), Output (each round's report), Evaluation (each rejection's feedback, then the accept's `--checked` or the fail's note). Each entry is kept verbatim after a one-line comment, `<!-- agentop entry P2_M1A2-2 lines 14 fields 1,1,1,5,3 -->`, which counts its lines and each free-text field's. A report may then hold any line, even one that looks like an entry heading or an `Evaluation:` line, and an update replaces the whole entry. Entries written before these comments are read by their layout, without the leftovers of their older versions that the earlier writer kept after them, and only when exactly one placement of their round lines renders back to them (the journal tells whether a failed task's last round was reported). One that can't be read reliably, or that was edited so it no longer fits its comment, is shown in the Progress Viewer as written, with a notice. `agentop coordinator note M2A1 "…" [--by owner]` adds an entry for work done without a task, and `plan action set … --status done` needs an accepted task or a note on the action (or `--note`).
- **IDs.** A task is `P{N}_M{m}A{a}-{k}`: k counts per action from 1, so a retry or a second parallel task takes k+1, while rejected rounds stay in one task. The counter is in `counter.json`, updated under the pursuit lock, and survives a project re-created on its folder. `tasks.jsonl` is append-only (id, action, direction, session, time, event, status, round), so review can derive tasks, rounds and times per direction. A task's session keeps its short name; its ID is shown in its brief, reports and lists, and the task commands take either.
- **Resume.** `agentop coordinator status` is the resume view: a pending direction change first, then the Next, the current direction, the plan with its open milestones, the current milestone's execution entries, open tasks, and the yield checks below as warnings. The resume prompt and every after-clear note tell the Coordinator to run it. A Coordinator starting on a folder whose track is in use (more than the placeholder) gets the resume prompt, not the welcome.
- **Migration.** A new project gets `track/1/` with a placeholder direction and an empty M1, instead of `STATE.md`. A project with `STATE.md` and no `track/` works under the old `STATE.md` checks until its Coordinator runs `direction new`; then `STATE.md` is left in place and no longer checked.

**Tasks** (`agentop coordinator task`). Delegated work is a task on an action of the plan: `agentop coordinator task start --action M1A2 <name> --tool … --cwd … --goal … --accept … --artifact …` refuses without an action of the current plan that isn't done or dropped (once the project has a track), a goal, at least one acceptance criterion, and an artifact path that is a file inside the project folder (not `.project/`). It starts the session with a brief: the goal, the criteria, the artifact's absolute path, and how to report.

**Result names.** A task on an action names its results for the action, `P{N}_M{m}A{a}_` (`results/P7_M1A4_action-results.md`), so they can be found under it later. `task start` puts the prefix on the artifact's file name, `--artifact results/dev.md` becoming `results/P7_M1A4_dev.md`; a name that already has it is kept, and one with another action's or direction's prefix (`P7_M1A40_`, `P6_M1A4_`, `P7_M1A4-2_`) is refused before a task number is used. The prefix is the action's, not the task's: a retry (`-2`) has the same one. So that a retry never writes over an earlier result, a name already on disk or named by any earlier task's record gets `-{k}` before its extension (`P7_M1A4_dev-2.md`; then `-2-2`, …). The name chosen is stored relative to the project folder in `tasks.json` (`artifact_requested` keeps what was asked when they differ), and the same path goes into the brief (absolute), the `EXECUTION` entry, the report's check and notice, and the reject message; `task start` prints it when it changed it. The brief also tells the session to give every other file it writes under `results/` the same prefix (`results/P7_M1A4_tests.txt`) and to leave other tasks' results alone. Tasks on no action (`t3`, a project without a track) and tasks recorded before prefixes keep their paths as they are: nothing is renamed. The brief can be passed on stdin (`--prompt -`), so the shell leaves backticks alone. The session ends its work with `agentop coordinator task report "<summary>"`, which refuses while the artifact is missing (unless `--blocked`), records the round and tells the Coordinator, so a result does not depend on the session remembering to call back. The Coordinator then decides: `accept --checked "<what it verified>"` (the artifact must exist; the session is stopped), `reject --feedback …` (the next round; refused after the third), or `fail --note …`; each writes the execution entry and the action's status. A plain `agentop start` from a Projects Coordinator is refused unless `--untracked`, which review counts.

**Stop reasons** (`agentop coordinator yield`). Every Coordinator turn ends with one, and each is checked:

| Kind | Checked |
|------|---------|
| `done` | `--evidence`, `--next`; no open task; a review since the last task closed, with its reflection written |
| `waiting` | `--next`; at least one open task awaits a report |
| `owner` | `--question`, `--recommend`, `--default` (`--meanwhile` optional); it becomes a waiting-on-owner action and writes an owner review |
| `blocked` | `--need`, `--tried` |

Every yield is also refused, with a message naming the fix, while:

- there is no `track/` yet, or the current direction has no direction text (except `owner`: asking for it is the fix);
- an addendum of the current direction has no plan change after it, and wasn't recorded with `--no-plan-change` (except `owner`);
- a direction change is pending and no task is open (except `owner`): the fix is `direction new`;
- an action is done with no execution entry and no note;
- every action of a milestone is done or dropped, but the milestone isn't closed with a summary (`milestone close M1 --summary -`);
- a report waits for the Coordinator's decision.

A project still on `STATE.md` (no `track/`) is checked as before: refused while `STATE.md` is missing a section, still has no objective once tasks exist, or is older than the last closed task.

**Next** (`--next`). What the Coordinator will do next and why: the one thing a cleared context needs that the track doesn't already hold. `waiting` and `done` refuse without it, or with a placeholder (`TBD`, `…`, `<…>`, `continue`, fewer than eight letters); `owner` and `blocked` take it optionally. Each yield that has one replaces `track/<N>/NEXT.md` whole (a temporary file, then a rename), with the date and the yield's kind, and records it on the yield event. `agentop coordinator status` prints it first, and the prompt after a clear includes it verbatim. A project still on `STATE.md` keeps it in `.project/NEXT.md`.

**Clear after done.** A Coordinator's context grew with every report and every check it ran: one that never cleared ran at 150–245k tokens for days, so each wake cost 1–4M input tokens and took most of a Codex Plus 5-hour limit, while the track already carries the plan across a clear. Earlier versions cleared at every wake after `waiting`, `done` or `owner`, at turn end when the context passed 60% of the window, and on `yield --clear`. That cleared Coordinators in the middle of their work, and could take an owner's question off the screen. The owner chose one simpler rule: **agentop clears a Coordinator's context automatically only once, after the turn that yielded `done` has ended.** Progress lives in the track, `NEXT.md` and `results/`, which the clear doesn't touch; `waiting` persists its Next the same way and keeps the context.

The agreed timing is **clear_t2 only**: after results are accepted and `yield done` records progress, reserve a clear until the current CLI turn has fully completed. **clear_t1 is disabled**: after delegation, `yield waiting` records progress but neither clears nor reserves a clear. Worker reports continue in the existing context, or the Coordinator restores context from the progress files if it was already cleared. `yield owner` keeps the review and question visible while awaiting the owner's answer.

Nothing else clears: not a `waiting`, `owner` or `blocked` yield, not a task report, blocked report or notice (they are typed as they are), not the context's size (a large context only warns: the Input bar's context warning, [0_12_04_input.md section 2](0_12_04_input.md#2-in-the-box)), not closing a milestone. `yield done --keep` keeps the context instead. `--clear` is accepted only with `done`, where it is already the default; with `waiting`, `owner` or `blocked` it is refused, so they can't ask for a clear, and `--clear --keep` is refused as a contradiction. A `clear.pending` left in an older log is ignored. The owner can still clear by hand: the Input bar's reception offers it, and the owner decides ([0_12_04_input.md section 4](0_12_04_input.md#4-reception)).

**When the done clear happens.** The yield runs inside the turn, and Codex refuses a `/clear` sent then ("'/clear' is disabled while a task is in progress"), so `yield done` only reserves the clear: the reservation is the yield event itself. The checker acts at the end of a Coordinator turn, a `done` in the status feed 2 seconds old, seen on the scan tick through a per-session subscription, and only when that `done` came after the yield. In the service, beside the tick and under the per-project wake lock, it checks that:

- the reservation still stands: the last yield is that `done`, without `--keep`, and no wake (a report, a notice, an owner prompt through the Input bar), other yield, or clear attempt was logged after it. A newer one drops it;
- no task is open (one started after the yield), no plan action waits on the owner, and the track checks pass;
- the status feed ([0_12_05_attention.md](0_12_05_attention.md#subscribe-to-status)) says, from the tool's own lifecycle events, that the turn ended at least a second ago (Codex can still refuse a `/clear` for a moment after its Stop). `working` is waited on up to 5 seconds, then `the Coordinator is busy`; `input` is `the Coordinator is waiting for input`; no status, `unknown`, or a state the feed took from the screen (Antigravity, an unmanaged or older session, the plugin off, the screen fallback's guesses) is `status unknown`;
- the input line holds no draft, read from a capture with its attributes (what is drawn dim is the tool's placeholder, not text);
- the session's own hook log (`signals/<hash>.jsonl`, written by the hooks agentop launches Claude and Codex with) proves the turn that ran the yield ended on its own with nothing after it: since the yield there is no `UserPromptSubmit` or `SessionStart` (the owner typed straight into the terminal, a queued prompt, a restart), there is at least one record, and the last is a `Stop`, not `Interrupt`, `StopFailure` or a tool event. Claude's `idle_prompt` notification, which comes on its own a minute after a Stop, doesn't count. No log is `status unknown`.

If any fails, `clear.skipped` is logged with the reason and the reservation is gone: a skipped clear isn't retried, since what blocked it (an owner typing, a new turn) is newer activity. Otherwise agentop types `/clear` (`clear.sent`) and waits up to 20 seconds for a sign it landed: for Claude, `~/.claude/sessions/<pid>.json` naming a new session ID (the file belongs to the innermost process when a launcher wraps Claude Code); for either tool, a cleared screen: the tool's banner (`Claude Code v`, `>_ OpenAI Codex`) back with no earlier prompt above the input line but `/clear` itself, and for Codex a footer that names no thread. On a sign it logs `clear.verified` (`why: yield done`, the sign and the seconds); without one, `clear.skipped` (`not verified within 20s`). Either way it types nothing after it: a prompt to carry on would start a turn that yields `done` again and clears again. A Coordinator whose status turns unknown while a clear is reserved gets one `clear.skipped` (`status unknown`), which drops it.

The next thing to reach a cleared Coordinator says so. A task event is typed after `[agentop] Your context was cleared. Run agentop coordinator status (it starts with your Next), then handle this:`, a due direction change, the Next and the open owner asks (an `Open questions for the owner:` block, one entry per action waiting on the owner with its Question, Recommend and Default); an owner prompt through the Input bar gets the same note. Without a clear before it, a task event is typed with only a due direction change or close request before it. Two events at once take turns (the lock), and either one logged before the done clear takes the lock supersedes it. Delivery runs in the service, where it queues with the Input bar's prompts (`POST /plugins/projects/projects/{name}/wake`); without the route, `task report` types it itself.

What this can't confirm: Codex gives only the cleared screen as a sign, so a redraw that looks cleared counts; the hook log shows submitted prompts, not typing, so the draft check is all that guards a prompt being typed, and an owner who starts typing between that check and the `/clear` can still lose the draft; a tool without hooks is never cleared.

**Task sessions that need attention.** The checker reads each task session's state in the status feed on the scan tick, and acts once per episode (a state, from the event that began it):

- **At a question** (`input`, from the hooks, or Codex's approval prompt on its screen) for 2 minutes: the Coordinator is told, naming the task and the session (`task.input`).
- **Working with no new event** for 30 minutes (a hung tool call, or a lost Stop the screen fallback guessed): the Coordinator is told (`task.silent`).
- **Done without a report** for 2 hours: the Coordinator is told (`task.quiet`) and inspects the session before deciding whether to wait, nudge it or fail the task. A turn can end while a background job runs; nothing fails a task on its own.

Notices to the Coordinator are wakes, like a report: typed as they are, never after a clear. One that finds a wake running or a draft in the Coordinator's prompt waits for a later tick. A session with no status from its hooks gets none. The thresholds are `task_input_after`, `task_working_after` and `task_unreported_after` in the project's `project.json` (seconds, or `2m`, `30m`, `2h`; `0` turns one off). `agentop coordinator task list` and `coordinator status` show each open task's feed state and its age, as `feed input 4m` (`unknown` when the feed has none), asked of the attention socket.

A Coordinator turn that ends without a yield is not counted: an idle screen changes too (Codex prints account-wide usage warnings into every pane at once, `/status`, a draft left in the prompt), and the count this once kept was mostly those ([7_coordinator-dogfooding.md](7_coordinator-dogfooding.md), 11-23 and 11-24).

**Reception** (Input bar). A Coordinator can't judge whether to clear its context before reading a request, and by then the request is in the long context. So with reception on, which is the default for a Projects Coordinator, the bar has a cheap model compare the owner's prompt with the recent conversation and the track's direction and current milestone (`STATE.md`'s Objective and Next in a project without a track), and when it looks like new work, offers to clear first; the owner decides ([0_12_04_input.md section 4](0_12_04_input.md#4-reception)).

**Review** (`agentop coordinator review`). It measures the Coordinator from `events.jsonl` and `tasks.json`, since the last review (`--all`: since the start), and writes `reviews/<time>.md`:

- stop reasons by kind (only recorded ones: turns that end without one aren't counted, see Task sessions that need attention);
- the share of stops handed back to the owner, with each question, recommendation and default listed, for the owner to judge whether it was needed;
- tasks opened, accepted, failed, rounds used, accepted in round 1, median time to a report, blocked and quiet reports, untracked sessions, tasks waiting over two hours;
- findings, each with what to do, and the trend of the main shares against the last review;
- a last section for the Coordinator's reflection, which asks the seven questions of 4.1.

The Coordinator runs it at each milestone, writes its reflection, keeps one change under Carried forward in `DIRECTION.md`, and tells the owner the path and top findings; `yield done` won't pass without it. It measures pursuit, the countable part of section 4.1, not result quality. `GET /projects/{name}/pursuit` returns the tasks, the all-time numbers and the latest report's path.

### 4.4 Other sessions work inside the project folder

A session other than the Coordinator usually works in a repository under `<project>/code/`, whose `AGENTS.md`/`CLAUDE.md` belong to the repository and aren't touched. Its first prompt starts with a short header: the project, the project folder's path, that the Coordinator is called `Coordinator`, its own name, and where code and project notes live. Then its task. Because the working directory is already inside the project folder, agentop doesn't pass an extra writable directory. A session explicitly started outside the project still receives the project folder through `--add-dir`.

## 5 Sending between sessions

`agentop send` already knows which tmux session it runs in (`Session.current()`); from that it finds the sender's project.

1. The target is looked up in the sender's project only: `agentop send dev "…"` from a project's Coordinator reaches that project's `dev`.
2. From a shell outside any session, it is `default`; `--project <name>` picks another.
3. Another project's session takes its full name: `agentop send other/dev "…"`.
4. The header is `[agentop send from <project>/<name>]`, so the receiver can answer.
5. A `readonly` session refuses it.

## 6 For plugins

Python, through the plugin API ([0_12_00_plugins.md](0_12_00_plugins.md#what-registerapi-gets)):

- `api.create_project(name, welcome, instructions, tool=None)`: make a project the plugin owns, write its Coordinator's instructions, and start the Coordinator, with `tool` when given (section 4). `api.check_coordinator_tool(name, tool)` makes the same check without changing anything, for a plugin with its own steps before creating.
- `api.start_coordinator(name)`: returns a Projects Coordinator only if already running/starting; otherwise refuses. For other plugins, it resumes or starts one as needed. Only `api.create_project` authorizes starting a Projects Coordinator.
- Other sessions are started with the core's `ops.start(project=…, readonly=…, counted=…)`, and the plugin hears about them through the session events (`api.on`).

The UI: the core's Active sessions and History sections, and its session tabs, take a project, so a plugin's feature reuses them as they are. The core's feature for `default` is Sessions.

The core's commands work for every project: `agentop project list`, `agentop project show <name>`, `agentop project sessions <name>`, and `agentop start --project <name> --name dev --cwd ~/.agentop/projects/<name>/code/<repo> [--tool claude] [--prompt "…"]` (from inside a session, `--project` defaults to its own). `agentop project create | close` make and close a core project; a plugin's project is its plugin's: `agentop coordinator create | close-project` for the Projects plugin's (it must be on), and `agentop dialogue start | remove`.

## 7 Features

### 7.1 Sessions (core)

The `default` project, without Started elsewhere and without a Coordinator. New session starts one (Claude with `--remote-control`); it gets no project header and no `--add-dir`.

### 7.2 Projects (plugin `projects`)

- **Left panel**: Projects (a New project button, then the list, the chosen one highlighted; choosing one shows its tabs and panels as they were left, from its `layout.json` ([0_10_ui.md](0_10_ui.md#project-layouts)), with both areas shown), then for the chosen project Active sessions and History. The New project button shows Projects with none chosen and its one **New project** buffer in the left area (moved back there, and the area shown, if needed), its name field focused: a name, the Coordinator's tool from the installed ones (the default one chosen first), and Create, or Enter. While it is being made the form is disabled; an error leaves what was typed; with no tool installed it says so and can't create. Made, the buffer closes and the project opens with its Coordinator tab active, unless another service or project was picked meanwhile. There is no New session: the owner asks the Coordinator, which starts the project's other sessions.
- **Middle panel**: every project has two fixed tabs that can't be closed or moved ([0_10_ui.md](0_10_ui.md#tabs)): **Coordinator: <name>** always in the left area and **Progress: <name>** (the Progress Viewer) always in the right area. A new or missing one is added first in its area (one saved in the other area is moved back, first); one a saved layout already has in its own area keeps its position among the project's other tabs. The Coordinator tab is keyed by the project, not by a session: it shows the terminal of the project's newest running or starting Coordinator (else its newest one, exited or failed), so a restarted or replaced Coordinator shows in the same tab, and with none it says that none is running and starts none (Connecting… until the sessions are listed). Opening the Coordinator from the session list shows that tab. A project saved before these tabs keeps its other tabs, sizes and panels, and gains them.
- **Right panel**: as Sessions. The project's fixed **Progress** tab in the right area opens the Progress Viewer: one direction of the track at a time (the current one, or one picked under Direction), with its `DIRECTION.md` and `PLAN.md` drawn as Markdown, then **Executions**: these three sections are all it has. Executions lists each action of that direction's plan, any action only a task, a file or a note names, and **Unlinked** for tasks whose records name no action; under each are its active tasks, its completed ones newest closure first (unknown times last), its result files, and its notes. Actions with an active task come first, so work in hand stays at the top; then the others by their newest completion, newest first; then those with no completion time. Each action shows its completed date and time. Completion uses its latest task closure or, for a done action, its latest coordinator/owner note; note times are approximate to the minute. A done action without a timestamp shows “Completed Unknown time”. Within each of these, and on equal times, they keep the base order: the plan's, then the others' by milestone and action number, then Unlinked. Each task opens to its input, output by round, and evaluation. Refresh reads it again, keeping the picked direction and the open tasks. The tab is named `Progress: <name>` and stays available when you hide the right panel. It reads `GET /plugins/projects/projects/{name}/progress[?generation=N]`, which never writes or wakes anything: the track's Markdown and `tasks.jsonl` are what it is built from, joined on task ID and direction, and `.project/tasks.json` adds what the Markdown can't hold (multiline fields, exact report times) when it is readable. Closure order comes from the journal's accept and fail times, then the task's `closed_at`, then the entry's `closed` minute (shown as approximate). Records it can't read are listed and skipped; files whose real path is outside the project folder are never read. An action's result files are the artifact each of its tasks' records names, wherever it is in the project (so older, unprefixed artifacts are there too), then the entries of `results/` whose names start with exactly `P{N}_M{m}A{a}_` for that direction: the digits are compared whole and without leading zeros, so `M1A1` never takes `M1A10`'s files nor another direction's. Each shows its name, whose it is (artifact of a task, or supporting), and its size, or why it can't be opened: not written, empty, a folder, not a regular file, or leading outside the project (a link out, or into `.project/`). A name opens the file in a file tab beside the viewer, through the File viewer's `project` source, among this project's tabs on the service the viewer was opened on, whatever is shown by then; text, Markdown and images show as for a session's files, and a binary file says so. `results/` is scanned up to 5000 entries (then a note says so) and an action lists up to 200 results; nothing is read until a file is opened.
- Commands: `agentop coordinator create <name>` (also loads a closed project's kept folder) and `agentop coordinator close-project <name> [--note …]`, run by the project's Coordinator only. The Coordinator starts other sessions with `agentop start` (section 6).

### 7.3 Dialogues (plugin `dialogue`)

A dialogue is a project with three sessions: Coordinator, and agents A and B (`readonly`, not `counted`, kept at 80×40). Its folder is the project folder, which A and B already share as their working directory, so `brief.md`, `meta.json`, `turns.jsonl` and `deliverables/` stay where they are.

- **Left panel**: Create new dialogue, then In progress and Finished. Picking a dialogue opens A and B side by side, as now.
- **New dialogue** (the wizard, or `agentop dialogue start`) creates the project and starts its agents and its Coordinator. To design a new dialogue, the Coordinator writes a brief and runs `agentop dialogue start`, which makes another dialogue with its own folder and Coordinator.
- When the dialogue ends, the orchestrator sends the Coordinator a note: done, why, and where the turns and deliverables are.
- The Coordinator can be opened from the right panel. It can be stopped, and is resumed when the dialogue is opened again, so old dialogues cost nothing.

## 8 When a plugin is off

Its feature, commands and routes go away. Its projects' sessions are stopped, after a warning, as Dialogues does today; their folders are kept, and turning the plugin on again shows them. Projects Coordinators stay stopped; dialogue Coordinators resume when opened.

## 9 Moving existing data

- Every session and history entry in `~/.agentop/state/sessions.json` goes into `default`. A name with the date an earlier resume added (`fix-auth 2026-11-01 10:00`) loses it. Names only have to be unique among running sessions, so ended ones may share one.
- Each folder in `~/.agentop/plugins/dialogue/dialogues/` moves to `~/.agentop/projects/<its name>/`, owned by `dialogue`. Its Coordinator is created when it is first opened.

## 10 Open questions

- Whether review should also judge the transcripts (an LLM reading the turns that ended `owner` or `blocked`, and saying whether they were needed), beyond what the event log counts.
- Whether the Projects feature should show the tasks and the latest review beside the sessions (the route is there).
- Whether the draft check and the clear's verification can come from the tools too (a `SessionStart` after `/clear`, a prompt-typed event), so the Coordinator stops reading the screen altogether; for now a clear also needs a recorded `done` yield, and a draft is read from the input line's attributes.
