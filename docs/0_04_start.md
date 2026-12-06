# Starting from a prompt

How Sessions starts and tidies its sessions, and how agentop learns which models each installed tool supports: the owner types a first prompt, and agentop works out the tool, model, name and working directory, starts the session with that prompt, and later closes sessions left idle. It changes Sessions (the `default` project) only; a project's sessions are started by its Coordinator as before ([0_13_projects.md](0_13_projects.md)). Where it sits in agentop is in [0_00_design.md section 4.7](0_00_design.md#47-starting-from-a-prompt).

Its routes (`/start/…`) were `/api/v2`'s and went with it; the start is to come back as a plugin ([0_09_api.md 9](0_09_api.md#9-not-in-the-api-yet)). The harness catalogue is at `GET /api/v3/conn/harnesses`.

## 1 Why

- **Convenience.** New session asked for a tool, a folder and a name before any work could be said. Most of that can be read from the work itself.
- **A trial for the Coordinator.** A Coordinator also has to pick a tool and model for each task, and today picks from habit. Sessions is where that choice is tried first, with the owner watching each one and correcting what is wrong: the corrections are the measure ([section 6](#6-the-record)). What holds up here is meant to serve `agentop coordinator task start` later; the Coordinator is not changed yet.

## 2 What was decided (2026-11-24)

- **Not a feature, and not a session.** It was first proposed as a long-running reception session, like a Coordinator, that every prompt goes to. Turned down: each prompt stands alone, so such a session's context would only pile up unrelated requests (the very thing the input bar's reception exists to clear), its answer would have to be read off a screen, and a TUI turn is slow. What it does is a one-shot cheap-model call per prompt (the **probe**) and plain service code. The conversation itself moves to the new session at once.
- **The probe judges the task; code picks the model.** The probe says what kind of task it is and how hard (a **tier**); the **chooser** turns the tier into a tool and model from a catalogue, by installed tools, the owner's order, and the quota left. Quota changes by the minute and a cheap model weighs it badly; code's choice can be explained in one line and reused by the Coordinator without trusting a cheap model. A tool or model the prompt names always wins.
- **Routing by the prompt and the owner's defaults, not tier or quota (2026-12-03).** Replaces the chooser for Sessions. The probe picks the tool best suited to the prompt, named or not; the model is the one the prompt names, else the owner's default for that tool (`default_models`), else the tool's own configured default. Tier and quota are still recorded and shown, and decide nothing. `tool_order` is gone. The chooser stays only for Project Relay's `task recommend` ([section 4.3](#43-project-relays-recommend)).
- **The models are each tool's own list (2026-12-03).** A hardcoded roster went stale (agy's Gemini 3.8 had become Gemini 4 Hydrogen). agentop now asks each installed tool, without sending a prompt, and keeps the answer in `~/.agentop/harness_catalogue.json` ([section 4.1](#41-the-catalogue)).
- **New session.** The button in Sessions' left panel opens the **start buffer** in the left area. Its tab can be closed and reopened.
- **The words that ask for the session stay with agentop (2026-11-24).** A prompt like "please open a new session for dev agentop" was handed over as typed, and the new session read it as its task and opened another session. The probe now also gives the **task**: the prompt with only those words taken out, the rest word for word. A cheap model that rewrote whole prompts would lose detail, so it only cuts, and the row shows the cut before launch. When nothing is left, the session starts with no first prompt.
- **Tidying is code, on a timer.** A session idle for `idle_hours` is closed, and a start at the limit first closes the session idle longest. Closed sessions are in History and resume as before.
- **The probe runs on agy by default**, using a light model from its current catalogue. The owner can change its CLI and model in the buffer.
- **Quota is informational.** Sessions routing uses the prompt and probe; quota never changes their choice.

## 3 The probe

`POST /start/probe {prompt}` runs the probe tool's one-shot command (`Harness.ask`) with:

- the prompt, cut to 6,000 characters;
- the installed tools and the catalogue's model IDs, labels and descriptions;
- candidate working directories: the folders of the owner's sessions in the last 30 days (every project), newest first, and the Git repositories directly under the usual roots (`~/workspace`, `~/code`, `~/src`, `~/projects`, `~/repos`), at most 40.

It answers JSON: `title` (a few words, the session's title), `name` (a short name, `[a-z0-9-]`), `kind` (`code`, `writing`, `research`, `chat`), `tier` (`light`, `standard`, `complex`), `tool` (the installed tool best suited to the prompt, judged from the catalogue's model descriptions; the one the prompt names, if any), `tool_named` (whether the prompt named it or a model of it), `model` only when the prompt names or asks for one, `cwd` (one of the candidates, a path the prompt names, or `none` when the task needs no files), `cwd_sure` (false when it is guessing), `reason` (one sentence), and `task`: the session's first prompt, which is the prompt with only the words asking for the session taken out: the request to open one, and which tool, model, folder or project it is for ("open a new session for dev X", "start a codex session in X to"). It is "" when nothing is left. A prompt over 1,500 characters isn't cut, because copying it out would take the probe too long.

agentop checks what it got: a `cwd` that isn't a directory is dropped, a tool that isn't installed is dropped, a model goes to the tool that lists it (the probe's tool first, then any other installed one) or is dropped, a missing tier is `standard`, and a missing `task`, or one longer than the prompt, is the prompt itself. If the probe fails or takes over 40 seconds, the start goes on without it: the title is the prompt's first words, the tier `standard`, the task the prompt as typed, and the folder is asked. A task that needs no files runs in the project folder, `~/.agentop/projects/default/`.

## 4 Models and routing

### 4.1 The catalogue

`agentop/harnesses/catalogue.py` finds each agent tool's program, on the PATH of the user's login shell (where sessions run) and on its own, asks each one found which models it supports, and saves the answer, atomically, in `~/.agentop/harness_catalogue.json`. No prompt is sent, so nothing is billed, and agentop never guesses a list:

| Tool | How it is asked | What it gives |
|------|-----------------|---------------|
| claude | `claude --print --input-format stream-json --output-format stream-json` with one `initialize` control request on stdin, then stdin closed: the SDK's handshake, which runs no turn | The `/model` picker's list: value (alias such as `opus`), resolved ID, label, description; the `default` entry is the model the tool starts with. The response's account details are dropped |
| codex | `codex debug models` | Its model catalogue (the server's, as Codex caches it); `hide` models are left out, `priority` orders the rest. The default is `model` in `~/.codex/config.toml` |
| antigravity | `agy models` | One `<id>\t<label>` line per model the account can use |

Each tool's `--version` is kept too. Each command has 25 seconds (`--timeout`); the tools are asked in parallel, run as the user's shell finds them (an alias or function runs through that shell), and a hung one is killed with its process group.

Each tool's entry has `status`: `ok`; `error` (with a one-line `error`, with tokens and email addresses taken out; the models from the last good ask are kept, `stale: true`, and `ok_at` says when); `missing` (not on PATH: no models); or `unsupported`. `source` names how the list was got. A model's **tier** is inferred from the tool's own words, and is only a hint: an effort suffix (`(Low)` light, `(Medium)`/`(High)` standard, `(XHigh)`/`(Max)`/`(Thinking)` complex), else its description (`complex`, `most capable`, `toughest` complex; `fastest`, `quick`, `affordable`, `easier`, or `fast` together with `simpler` light), else standard.

**When it is made and refreshed.** `agentop serve` is the first thing a user runs: when there is no catalogue, it refreshes before it listens, and waits for it. After that the file is the only answer to which tools are installed, where, and what they list (`harnesses.installed()`, `listed_models()`), so every read is fast and nothing asks a tool. A tool installed, removed or updated since is seen after a refresh: `agentop harness-catalogue refresh`, `GET /conn/harnesses?refresh=true`, the desktop installer after it installs agentop, and `agentop service update` after it installs (a failure there fails neither). Code that asks which tools are installed before there is any catalogue fails with "not set up" (`catalogue.NotSetUp`) and doesn't ask the tools itself.

**Who uses it.** Sessions and Project Relay offer and accept only what a tool listed (`Harness.listed_models()`); a tool that has listed nothing offers only its configured default (`model: null`). The builtin roster in each tool's module (`builtin_models`) is kept only for older callers when nothing is listed: `agentop start --model` and the Coordinator's `task start` validate against the list when there is one, else against it. Model names match ignoring case and punctuation, by label, ID or alias ("opus", "Opus 5.5", "claude-opus-5-5", "gpt 6.2 sol").

### 4.2 Routing a Sessions start

In order, with the first that applies deciding:

1. **What the prompt names, read by code.** A model's full label or ID in the prompt ("GPT-6.2-Sol", "Opus 5.5"; a bare alias like "haiku" is not taken, prose uses it) gives the model and its tool, whatever the probe chose. A tool word (`claude`, `codex`, `agy`, `antigravity`) gives the tool. This also keeps what the prompt names when the probe fails.
2. **The probe's tool and model**, checked as in section 3.
3. With no tool at all (no probe, nothing named), `claude`, else the first installed tool.

The model, when none is named, is the owner's `default_models[tool]`, or none at all, so the tool starts on its own configured default. A default the tool no longer lists falls back the same way, and the decision's line says so. Tier and quota never pick the tool or model. The decision carries a line saying why ("codex chosen by the probe; GPT-6.1 Terra, its default in settings").

### 4.3 Project Relay's recommend

`agentop project-relay task recommend --tier T` keeps the old chooser, on the listed models: for the tier, the candidates are that tier's first listed model on each installed tool, ranked by quota (the highest `used_percent` of the tool's windows; at 90% or more last; otherwise lower use first when two tools differ by 20 points or more), ties going codex, claude, antigravity. An unknown quota counts as 50%.

## 5 Tidying

On a check every minute, for the `default` project's counted sessions that agentop started:

- **Idle.** A session's last activity is the last output in its agent's window (tmux's `window_activity`), the signal the Waiting for input plugin reads. One with none for `idle_hours` (default 24) is stopped, and moves to History. A screen that keeps redrawing (a clock, Codex's warnings) counts as active, so tidying errs towards keeping.
- **The limit.** `max_active_sessions` is one limit for the machine. A start from the buffer at the limit first stops the `default` session whose last activity is oldest, if it has been idle for at least 10 minutes; if none has, the start is refused and says so. Starting never stops a project's session.
- A session closed by either is marked in the record with why.

## 6 The record

`~/.agentop/projects/default/.project/starts.jsonl`, one line per event: each probe (prompt, what it answered, the candidates, its tool and model, time taken), each choice (tier, quota seen, the chooser's line), what was started (with the first prompt it was given, and which of tool, model, name, folder and prompt the owner changed before it started), and each session closed by tidying. The owner's changes against the probe's and the chooser's answers say how often each is right, before the chooser is offered to the Coordinator.

## 7 Settings

Kept on the service (`~/.agentop/state/start.json`) and edited from the start buffer's settings. The connection's Status tab also offers **Default models** for its installed CLIs. Both views share the settings for that service. The app sends one change at a time per connection, and the service serializes saves.

- `probe_tool` and `probe_model`: the probe's tool, which must be installed and have a one-shot command, and a model it lists as light; `null` takes its `ask_model` while it lists that as light, else its first listed light model. Default `antigravity`. At probe time a saved model the tool no longer lists as light gives way to one it does, and a tool with none gives way to the next installed tool that has one. A tool listing no light model can't probe (`can_probe` false in `GET /start/models`).
- `default_models`: `{tool: model or null}`, merged per tool when saved, each a model the tool lists; null or absent is the tool's own default.
- `idle_hours` (default 24; 0 turns idle closing off).

Only what a save changes is checked against the catalogue, so a model the catalogue has since dropped doesn't block changing something else. An old `tool_order` is ignored.

## 8 In the app

The New session button opens the start buffer in Sessions' left area. It has the input box, settings, and temporary rows for starts still in progress. It shows no session history.

1. Sending clears the box. The row reads "Prompt received · working out where to run it…".
2. With the probe's answer it reads "Launching **title** in 3s", with the tool, model and folder as chips and **Change**, **Launch now** and **Cancel**. When the task differs from what was typed, the row shows it as "First prompt …", or "No first prompt" when nothing is left. Change can edit it. The 3 seconds are for catching a wrong folder before an agent starts working in it. Change opens the chips for editing and stops the countdown until Launch.
3. When the folder isn't known, the row asks for it instead of counting down: the best candidates as buttons, and a field.
4. On launch the session starts with the task as its first prompt, or with none, and opens in a tab next to the buffer, unless the owner has started typing another prompt. The temporary row disappears. The sidebar lists the session.

`GET /start/recent` lists the rows, `GET /start/models` the catalogue: per tool `installed`, `can_probe`, `ask_model` (the probe's default model on it), `models` (`{id, label, tier, aliases, description}`, only what it listed), `quota` (shown only), and `discovery` (`status`, `source`, `version`, `queried_at`, `ok_at`, `stale`, `error`, `default_model`). `POST /start/models/refresh` refreshes (joining one in flight) and answers the same. `GET`/`PUT /start/settings` are the settings.
