# Dialogues plugin

## 1 Overview

The Dialogues plugin (`src/agentop/plugins/dialogue/`, UI in `ui/src/plugins/dialogue/`) orchestrates two agent CLI processes collaborating on a shared task. The orchestrator relays messages between them, enforcing a structured protocol so it can extract and forward only the agent's intended output. How plugins work in general is in [0_12_00_plugins.md](0_12_00_plugins.md); the modules are listed in [0_03_architecture.md 5](0_03_architecture.md#5-dialogues-a-plugin).

Each dialogue is a project, `~/.agentop/projects/<scenario>_<brief>_<id>/`, owned by `dialogue` (older ones in `plugins/dialogue/dialogues/` are moved in on first use), with a minimal **Host** session, started with the dialogue, that the owner can talk to about it. Its agents are `readonly` and not `counted`. When the dialogue ends, the Host is sent a note to read the turns and deliverables and write `summary.md` ([0_13_00_projects.md 1](0_13_00_projects.md#1-project-types)).

The app has a Dialogues feature (section 8): a wizard starts one, and each one's two agents are shown side by side, live while it runs and as transcripts once it ends.

### 1.1 A plugin, not core

Dialogues are one way of using agents, not what an agent is, so they are a plugin ([design 12.1](0_00_design.md#121-core-and-plugins)). They were also the test of the plugin system: if the loader and its API can carry dialogues, they can carry the features after it.

- **What the plugin holds:** the model, orchestrator, parser, status and scenarios, the routes under `/api/v3/plugin/dialogue/`, the `agentop dialogue` commands (through `register_cli`), the Dialogues feature, and the "dialogue" badge on session rows.
- **What the core keeps:** nothing dialogue-specific, only the generic pieces dialogues need: starting a session in a project under a given short name, with the `readonly` and `counted` flags; `Actor` send and receive; stop. A dialogue's agents (`dia{id}a`, `dia{id}b`) are ordinary managed sessions in the dialogue's project.
- **Done when**, and still true: the core test suites pass with both dialogue folders deleted.

### 1.2 When the plugin is off, removed, or fails

- The Dialogues feature, the session badges, and the `/plugins/dialogue/` routes disappear. `agentop dialogue` says the plugin is off.
- A running dialogue is stopped as if its Stop button were pressed: the relay ends and the dialogue is saved as stopped. Status warns before turning the plugin off while any dialogue is running.
- Saved dialogues are never deleted, and turning the plugin on again shows them all.
- Sessions, terminals, history, and service control are unaffected.

## 2 How it works

1. The app's New dialogue wizard or `agentop dialogue start` makes the dialogue's folder and brief, then launches two agent tmux sessions, its Host, and a background orchestrator process. The agents are sessions in the dialogue's project, `readonly` and not `counted`: Sessions doesn't list them, their terminals are read-only, and their windows are kept at 80×40 whoever watches them, since the orchestrator reads replies off the screen.
2. The orchestrator subscribes to the attention plugin’s status feed for each agent, sends turn prompts to agent A, waits for completion, extracts the message body, and forwards it to agent B — then alternates. It waits during input requests. If the service or attention plugin is unavailable, status-dependent progress pauses until the feed returns.
3. Agents signal completion by setting `status:complete` in their delimiter block.
4. The orchestrator stops when it sees a complete signal, reaches `max_turns`, or is manually stopped.

## 3 Protocol

### 3.1 Delimiter format

Every agent response must be wrapped in `BEGIN`/`END` delimiter blocks at the end of the output:

```
--- BEGIN {name} turn:{turn} nonce:{nonce} status:continue ---
message body here
--- END {name} turn:{turn} nonce:{nonce} status:continue ---
```

To signal completion:

```
--- BEGIN {name} turn:{turn} nonce:{nonce} status:complete ---
final summary here
--- END {name} turn:{turn} nonce:{nonce} status:complete ---
```

- `name` — the agent's role name from the scenario (e.g. `PM`, `Strategist`)
- `turn` — monotonically increasing turn number
- `nonce` — 4-byte hex value unique to each turn, prevents stale matches
- Everything outside the delimiters is the agent's private workspace and is not forwarded

### 3.2 Retry on missing delimiter

If no valid delimiter block is found, the orchestrator sends a recovery prompt (up to 2 retries) before halting with status `agent_missing_delimiter`.

### 3.3 Parser

`plugins/dialogue/parser.py` scans scrollback bottom-up using `in` matching (not `startswith`) so a leading `●` prefix from Claude Code's renderer does not break detection.

## 4 Scenarios

A scenario TOML file defines the role prompts for both agents. Built-in scenarios are in `src/agentop/plugins/dialogue/scenarios/`.

### 4.0 Scenario vs Brief Policy

Keep scenarios generic and deliberate. Put topic-specific substance in the
brief.

Use this rule of thumb:

- If the difference is **what should the agents review, research, decide, or
  produce**, write a new brief.
- If the difference is **how the agents should collaborate, argue, route turns,
  or decide completion**, write a new scenario.
- If the dialogue needs a different number of roles, routing pattern,
  completion protocol, authority structure, or review loop, write a new
  scenario.

The scenario owns interaction mechanics: role relationship, turn-taking,
challenge pattern, completion markers, and shared workflow expectations.

The brief owns the domain problem: topic, sources, evidence rules, constraints,
deliverables, acceptance criteria, and any project-specific decision policy.

### 4.1 TOML format

```toml
name = "my-scenario"

[settings]
max_turns = 40

[role_a]
name = "Strategist"
prompt = """
Your name is {name_a}. You are collaborating with {name_b} on: {brief}
...
"""

[role_b]
name = "Challenger"
prompt = """
Your name is {name_b}. You are working with {name_a}.
...
"""

[opening]
prompt = """
You are collaborating on the following project:
{brief}

Shared progress file: {progress_file}
Begin now.
"""
```

### 4.1a The brief's template (`summary`, `description`)

A scenario can carry a one-line `summary` and a `description`: the template of its brief, in Markdown, with `{field}` placeholders. The New dialogue wizard shows the description, asks for every field (all are required), and saves the filled-in description as `brief.md`. The `title` field names the dialogue and its folder. `{name_a}` and `{name_b}` are filled in with the role names; `{brief}`, `{topic}` and `{progress_file}` are reserved for the role prompts and never asked for. A scenario without a description asks for a `title` and the whole brief (`brief_text`).

```toml
name = "my-scenario"
summary = "Strategist proposes, Challenger stress-tests."
description = """
# {title}

## Goal
{goal}

## Deliverables
{deliverables}
"""
```

The four scenarios at the top of `scenarios/` have descriptions; the ones under `shelf/` use the default.

### 4.2 Template variables

| Variable | Value |
|----------|-------|
| `{name_a}` | Role name for agent A |
| `{name_b}` | Role name for agent B |
| `{brief}` | Contents of the `--brief` file |
| `{progress_file}` | Path to `~/.agentop/projects/<scenario>_<brief>_<id>/progress.md` |
| `{topic}` | Alias for `{brief}` (legacy compat) |

### 4.3 Built-in scenarios

In `scenarios/`, each with a brief template (4.1a); `scenarios/README.md` describes them:

| File | Roles | Purpose |
|------|-------|---------|
| `product-direction.toml` | ProductStrategist / ProductCritic | Product direction, scope and non-goals |
| `implementation-requirements.toml` *(default)* | ProductOwner / TechnicalArchitect | Turn a direction into implementation requirements |
| `implementation-handoff.toml` | ImplementationLead / CodeReviewer | A handoff for a single code agent, audited |
| `explorer-critic.toml` | Explorer / Critic | Research from the brief's sources, verified by reading them again |

Older or domain-specific ones, in `scenarios/shelf/`:

| File | Roles | Purpose |
|------|-------|---------|
| `pm-sde.toml` | PM / SDE | Product manager drives, engineer implements |
| `strategist-challenger.toml` | Strategist / Challenger | One proposes, one stress-tests |
| `strategy-discovery.toml` | StrategyExplorer / WorkflowCritic | Strategy discovery |
| `investment-product-strategy.toml` | ProductStrategist / InvestmentSkeptic | Investment product strategy |
| `architect-implementer.toml` | Architect / Implementer | Design then build |
| `builder-reviewer.toml` | Builder / Reviewer | Build then review |
| `researcher-skeptic.toml` | Researcher / Skeptic | Research under scrutiny |
| `bull-bear-judge.toml` | Bull / Bear / Judge | Investment thesis debate |
| `red-team-blue-team.toml` | Red / Blue | Adversarial security review |
| `junior-senior.toml` | Junior / Senior | Mentored implementation |
| `planner-executor.toml` | Planner / Executor | Plan then execute |
| `productive-pessimistic.toml` | Productive / Pessimistic | Optimist vs. skeptic |
| `software-team.toml` | Team roles | General software team |
| `trading-researcher-reviewer.toml` | Researcher / Reviewer | Trading strategy research |

## 5 Persisted files

Each dialogue gets a directory at `~/.agentop/projects/<scenario>_<brief>_<id>/` (the folder is named from the scenario name and brief filename; `<id>` is an 8-char unique token):

| File | Contents |
|------|----------|
| `.meta.lock` | Empty; the lock `meta.json`'s writers take. Not listed in the app, not content |
| `meta.json` | ID, agent names, tmux sessions, status, the orchestrator's PID and its start identity (`pid_started`), start and end time |
| `brief.md` | Copy of the `--brief` file |
| `scenario.toml` | Copy of the scenario file used |
| `turns.jsonl` | One line per message an agent sent: `turn`, `side` (`a` or `b`), `name`, `status` (`continue` or `complete`), `body`, `at`. The transcript the app shows. Dialogues from before it was kept (2026-11-15) are read from `dialogue.log` instead |
| `dialogue.log` | Orchestrator logs: idle detection, status changes, and each turn's parsed body length plus the full message body |
| `progress.md` | Shared progress file the agents read and update |
| `deliverables/` | Created by the agents if the scenario/brief asks for it — both agents share this directory as their cwd |

### 5.1 Process identity: what Stop and Remove signal

A PID alone is not the orchestrator: once it ends, the system may give the number to any other process. So the PID is saved with the process's start identity (`pid_started`), and `agentop/procid.py` checks both before every signal: at SIGTERM, again while waiting, and right before SIGKILL. On Linux the identity is `proc:<boot id>:<start ticks>` from `/proc`, which no clock change moves (psutil's `create_time` adds the current boot time, which NTP or a resume can shift); elsewhere it is the wall-clock start time, and a mismatch there counts as replaced only if the process's command line is not this dialogue's runner. Also on Linux the check is made on a pidfd opened before it, so the number cannot change hands between check and signal; elsewhere `psutil` rechecks as it sends. Stop, Remove, bulk removal, turning the plugin off, and a Stop during launch all go through it.

The orchestrator records its own identity with its first write (`running`), and the launch records the one it started; whichever comes first, the other keeps it. `meta.json` is replaced whole on every write (never truncated in place, so a reader sees the old file or the new one, mode 0600), and writers take turns on a lock file of its own, `.meta.lock`, each starting from what is on disk, so neither drops what the other saved; a write to a dialogue removed meanwhile does not bring it back (Remove deletes the folder holding the lock), and a runner that finds its dialogue already stopped does not run. Only a stopped or removed dialogue, as the locked write itself reports it, makes the launch end the process it just started (through its `Popen`). A `meta.json` that cannot be read is neither: the launch leaves the process running and says so, and Stop and Remove refuse with "cannot be read" (409) instead of "not found". A Stop or Remove that read the dialogue just before a PID was recorded ends that process as well, then finishes.

| Standing | Meaning | What happens |
|----------|---------|--------------|
| verified | PID and start time match | signalled; SIGKILL if it ignores SIGTERM |
| gone | no process at the PID, or a zombie | nothing to signal; Stop or Remove finishes |
| replaced | the PID has another start time | the orchestrator ended; the newcomer is never signalled; Stop or Remove finishes |
| unverifiable | malformed `pid`/`pid_started`, no access to read the process, or an old record (no start identity) the command line does not confirm | nothing is signalled; **the dialogue stays as it is** (status, PID, folder, tmux sessions) |

Stop and Remove then fail with the reason: the CLI prints it and exits 1, the API answers 409. Bulk removal and Turn off go on with the other dialogues and report what they left.

**Old records.** A dialogue saved before `pid_started` existed has a PID and no start time. It is accepted only if the process's command line ends `-m agentop.plugins.dialogue.runner <this dialogue's folder name>`: no other process has that, and another dialogue's orchestrator names another folder. If the PID is gone it is treated as gone. Anything else is unverifiable. To recover, check `ps -p <pid> -o args=`: if it is not an agentop dialogue runner, the orchestrator is long gone, so set `"pid": null` and `"pid_started": null` in the dialogue's `meta.json`, then Stop or Remove as usual. If it is that dialogue's runner, kill it by hand first. A new record is never recovered this way: replaced and gone are decided by the start time, so only a malformed or unreadable one needs the edit.

**tmux sessions.** Closing them does not depend on the PID. A session named in `meta.json` is closed if agentop's session record puts it in this dialogue's project, whether its agent runs, has exited, or never came up (an interrupted launch). One of the same name that is not (another project's, or a plain tmux session) is left open. Stop and Remove, one or in bulk, return those as `sessions_left` and the CLI prints them; after Remove the record naming them is gone, so this is where they are told. Sessions a launch just started itself are closed by name.

## 6 Adding agents to a dialogue

Any supported tool (`claude`, `codex`, `antigravity`) can be assigned to either role. Mixed-tool dialogues are supported:

```bash
agentop dialogue start \
  --agent-a claude \
  --agent-b codex \
  --brief briefs/my-task.md
```

## 7 Bracketed paste

Every tool's `send_text` (in `harnesses/`) sends text as one bracketed paste (ESC[200~…ESC[201~), so a line break stays in the prompt. A plain tmux paste turns each line break into Enter: Codex and Antigravity submit on it, and so does Claude Code when the paste is short (a long one it buffers as a paste anyway). Claude moved to bracketed paste on 2026-11-17, after short two-line prompts from the Input bar arrived as two prompts.

This is handled transparently: the `Actor` types with its tool's `Harness.send_text`.

## 8 In the app

The Dialogues feature (`ui/src/plugins/dialogue/`), laid out as [0_10_ui.md](0_10_ui.md) says:

- **New dialogue** (in the left panel's Create new dialogue section, and on the background shown while no tab is open) opens the wizard in a tab: pick a scenario, fill in its brief's fields, pick each agent's tool and the maximum turns. Starting returns at once; the agents and the Host boot in the background, and the dialogue shows as Starting until its orchestrator runs.
- **The left panel** has two sections, In progress and Finished. Each dialogue is a project with its own tabs ([0_10_ui.md](0_10_ui.md#project-layouts)): picking one shows its tabs as they were left, and agent A in the left area and agent B in the right one when it has none or is picked again. The wizard belongs to no dialogue, so New dialogue shows none.
- **An agent's tab** shows its tmux session live and read-only while the dialogue runs (the service attaches with `tmux attach -f read-only,ignore-size` and drops anything typed, and the terminal scales its font to show the whole window). Once the dialogue has ended it shows the agent's messages from `turns.jsonl`, drawn as Markdown.
- **The right panel** shows the dialogue's status, scenario, agents, times and folder; its stats (turns, messages and words per agent, how long it took, what ended it, format retries); its artifacts (the files under `deliverables/`) and its brief and progress, each opening in a tab; Open the Host; and Stop and Remove. Remove asks first, then stops the agents if they run and deletes the folder.

Routes, under `/api/v3/plugin/dialogue/`:

| Method | Path | What |
|--------|------|------|
| `GET` | `/scenarios` | The built-in scenarios, with their brief template and fields |
| `POST` | `/dialogues` | `{scenario, values, agent_a, agent_b, max_turns}`: check every field, make the folder and brief, start launching. 202 with `{id}` |
| `GET` | `/dialogues`, `/dialogues/{id}` | The list; one dialogue with its brief, progress, log tail and stats |
| `GET` | `/dialogues/{id}/turns` | The messages, in order |
| `GET` | `/dialogues/{id}/files`, `/dialogues/{id}/file?path=` | `brief.md`, `progress.md` and `deliverables/`; one of those files' text (first 1 MB). Nothing else in the folder can be read |
| `POST` | `/dialogues/{id}/stop` | Stop it and close both agents. 409 if its orchestrator cannot be shown to be its own: nothing is signalled and it is kept ([5.1](#51-process-identity-what-stop-and-remove-signal)) |
| `POST` | `/dialogues/{id}/host` | Its Host: running, or resumed or started now (Open the Host in the right panel) |
| `DELETE` | `/dialogues/{id}` | Remove it and everything in its folder; 409 as for stop, and it is kept |
