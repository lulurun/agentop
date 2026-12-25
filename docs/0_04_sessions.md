# Sessions: models and tidying

How agentop learns which models each installed agent tool supports, the owner's default model for each tool, how Relay's recommend picks a tool and model, how Sessions (the `default` project) closes sessions left idle, how a session starts and what is kept when it does not, and how the health of a started one is told. Where it sits in agentop is in [0_00_design.md section 4.7](0_00_design.md#47-models-and-tidying).

## 1 What was decided

- **The models are each tool's own list (2026-12-03).** A hardcoded roster went stale (agy's Gemini 3.8 had become Gemini 4 Hydrogen). agentop asks each installed tool, without sending a prompt, and keeps the answer in `~/.agentop/harness_catalogue.json` ([section 2](#2-the-catalogue)).
- **Tidying is code, on a timer.** A session idle for `idle_hours` is closed. Closed sessions are in History and resume as before; the app shows a project's 20 most recent ([UI](0_10_ui.md#sessions)).
- **The shell takes a launch once (2026-12-25).** Worker W7 never started: a leftover pyenv lock held its shell for 60 s, agentop gave up at 30 s and deleted its launch script, and the shell then ran a line pointing at nothing. Shell readiness is now its own stage with its own limit, a launch the shell takes late can start nothing, and every failure says whether that is certain ([section 6](#6-starting-a-session)).
- **No start from a prompt (2026-12-08).** Sessions once started a session from its first prompt: a one-shot cheap-model call (the probe) judged the task and folder, and a start buffer tab showed the choice before launch. Its routes went with `/api/v2`, nothing called it after, and it was removed with its tab. The chooser it once used stays as Relay's recommend ([section 4](#4-relays-recommend)).

## 2 The catalogue

`agentop/harnesses/catalogue.py` finds each agent tool's program, on the PATH of the user's login shell (where sessions run) and on its own, asks each one found which models it supports, and saves the answer, atomically, in `~/.agentop/harness_catalogue.json`. No prompt is sent, so nothing is billed, and agentop never guesses a list:

| Tool | How it is asked | What it gives |
|------|-----------------|---------------|
| claude | `claude --print --input-format stream-json --output-format stream-json` with one `initialize` control request on stdin, then stdin closed: the SDK's handshake, which runs no turn | The `/model` picker's list: value (alias such as `opus`), resolved ID, label, description; the `default` entry is the model the tool starts with. The response's account details are dropped |
| codex | `codex debug models` | Its model catalogue (the server's, as Codex caches it); `hide` models are left out, `priority` orders the rest. The default is `model` in `~/.codex/config.toml` |
| antigravity | `agy models` | One `<id>\t<label>` line per model the account can use |

Each tool's `--version` is kept too. Each command has 25 seconds (`--timeout`); the tools are asked in parallel, run as the user's shell finds them (an alias or function runs through that shell), and a hung one is killed with its process group.

Each tool's entry has `status`: `ok`; `error` (with a one-line `error`, with tokens and email addresses taken out; the models from the last good ask are kept, `stale: true`, and `ok_at` says when); `missing` (not on PATH: no models); or `unsupported`. `source` names how the list was got. A model's **tier** is inferred from the tool's own words, and is only a hint: an effort suffix (`(Low)` light, `(Medium)`/`(High)` standard, `(XHigh)`/`(Max)`/`(Thinking)` complex), else its description (`complex`, `most capable`, `toughest` complex; `fastest`, `quick`, `affordable`, `easier`, or `fast` together with `simpler` light), else standard.

**When it is made and refreshed.** `agentop serve` is the first thing a user runs: when there is no catalogue, it refreshes before it listens, and waits for it. After that the file is the only answer to which tools are installed, where, and what they list (`harnesses.installed()`, `listed_models()`), so every read is fast and nothing asks a tool. A tool installed, removed or updated since is seen after a refresh: `agentop harness-catalogue refresh`, `GET /conn/harnesses?refresh=true`, the desktop installer after it installs agentop, and `agentop service update` after it installs (a failure there fails neither). Code that asks which tools are installed before there is any catalogue fails with "not set up" (`catalogue.NotSetUp`) and doesn't ask the tools itself.

**Who uses it.** Default models and Relay offer and accept only what a tool listed (`Harness.listed_models()`); a tool that has listed nothing offers only its configured default (`model: null`). The builtin roster in each tool's module (`builtin_models`) is kept only for older callers when nothing is listed: `agentop start --model` validates against the list when there is one, else against it. Model names match ignoring case and punctuation, by label, ID or alias ("opus", "Opus 5.5", "claude-opus-5-5", "gpt 6.2 sol").

## 3 Default models

`default_models` maps each tool to the model it should start with when none is named, or to `null` for the tool's own configured default. The connection's Status tab sets them (**Default models**), through `GET`/`POST /api/v3/conn/default_models`. Each is a model the tool lists; a save is merged per tool and checked against the catalogue, and the service serializes saves. They are kept in `~/.agentop/state/start.json` (`harnesses/catalogue.py`'s `default_models()`), beside `idle_hours`.

The app's **New session** page preselects them. A start that names no model doesn't apply them: `agentop start` and the API run the tool on its own default.

**New session**, in Sessions' left panel, opens a tab with a name, a working directory, a harness and a model. The folder browser starts in the home folder of the user running the service (`GET /ui/dirs?path=~`); the harness is the first installed one, and the model that harness's default, or the CLI default when none is set or it is no longer listed.

## 4 Relay's recommend

`agentop relay fox execute ACTION --tier T` and `paxton consult` use the chooser (`plugins/relay/chooser.py`). A project's provider preferences, when it has some, decide first which tools are allowed and in what order ([0_13_01_relay.md 7.8](0_13_01_relay.md#78-provider-preferences)); what follows is the choice without them. `--tool` overrides it: no quota is read and the choice is deterministic. `--model` alone is a constraint: Relay uses a tool which lists that model, choosing by the rules below when several do, or refuses with the reason. Otherwise the evidence is gathered before the state lock (`plugins/relay/quota.py`), and the chosen tool is the first listed model of the tier on:

1. **Available providers only.** A tool is left out, with the reason, when it isn't installed.
2. **Measured quota**, read now without a model turn: Codex `app-server` `account/rateLimits/read` (else the newest rollout's `rate_limits`), Claude `claude -p /usage`, Antigravity `agy usage --json`. A reading is **unknown**, with a reason, when the read fails or is auth-gated, it is over 15 minutes old, a window has reset since it was taken, it belongs to another account than the Workers sign in with, or Workers use an API key. A limit scoped to some models counts only for them. 90% or a provider refusal is **exhausted**; among measured tools, one in a clearly lower 20-point band is preferred.
3. **Past outcomes** set aside a model which clearly fewer of the project's comparable Workers got signed off with in the first round. With few or old samples they change nothing. The rules are in [0_13_01_relay.md 7.9](0_13_01_relay.md#79-how-a-model-is-recommended).
4. **Observed history** rotates among the rest, unknown quota included, over the project's last 24 hours: a failed launch in the past hour with no success since goes last (before outcomes are looked at); then fewest admissions; then least metered noncached tokens (only when every candidate's samples are all measured); then least recently chosen; then codex, claude, antigravity. Unknown is never given a percentage, and token counts are never turned into one.

When every provider of the tier is exhausted or none lists a model of it, the nearest tier with room is used and the reason says so; with no room anywhere, the lowest measured use. The reason and the full basis are kept on the Worker (`selection_basis`, shown by `agentop relay status W1`; its `choice` holds the explanation), with a `provider.quota-observed` event per provider; accounts appear only as hashes. History is per Relay project, and quota is read per hire with a 20-second bound on each command.

## 5 Tidying

On a check every minute, for the `default` project's counted sessions that agentop started (`ops.close_idle`): a session's last activity is the last output in its agent's window (tmux's `window_activity`), the signal the Waiting for input plugin reads. One with none for `idle_hours` is stopped, and moves to History. A screen that keeps redrawing (a clock, Codex's warnings) counts as active, so tidying errs towards keeping.

`idle_hours` is read from `~/.agentop/state/start.json`: default 24, and 0 turns idle closing off. The app has no control for it; edit the file.

## 6 Starting a session

Every start goes through `core/launch.py`: the CLI, the app, Dialogue, Relay's roles and its Workers. The agent runs in the user's own interactive login shell, as typed there, so its `PATH`, aliases and functions are the ones the user has, and the pane stays a usable shell after the agent quits.

### 6.1 Stages

| Stage | Limit | Ends when |
|-------|-------|-----------|
| `creating` | | tmux has made the session |
| `shell` | `Harness.shell_timeout`, 90 s | the shell has taken the launch |
| `agent` | `Harness.start_timeout`, 30 s | the tool's process is among the pane's processes |
| `confirming` | | `post_start_hook` saw the tool ready |

**A one-time launch.** agentop writes a script, readable only by the user (`0600` in a `0700` folder under `~/.agentop/state/launches/`, named from the session), and types one short line into the pane at once: `mv` the script to a second name, and source it only if that rename worked. The rename is the claim. When the shell becomes ready it runs the line; agentop sees the script gone and knows the shell took it. This is how readiness is detected, positively: no sleep, and no guessing at prompts. If the shell limit passes first, agentop renames the script away itself. Exactly one of the two renames succeeds, so:

- a shell that becomes ready after agentop gave up finds nothing to rename and runs nothing, with no error: nothing of a withdrawn launch can start;
- a launch the shell took runs once: typing the line again finds no script;
- the line never sources a file that is gone, because it sources only what its own rename produced.

The script removes itself as it starts (an open file stays readable), notes `missing` if `command -v` (fish: `type -q`) finds no tool, runs the command, and notes its exit status. Long commands are never typed: the hook settings Claude and Codex get are only in the script. The line starts with a space, which keeps it out of history in shells set to ignore such lines, and survives a startup prompt that eats one key typed ahead, as zsh's first-run menu does. bash, zsh, sh and fish are tested; fish gets fish syntax.

### 6.2 Outcomes

A failed start raises `StartFailed` with a stable `reason`, `confirmed`, and `why`, which says why it is certain or why not. The session record keeps all of it as `failure`, beside `error`.

| `reason` | Confirmed | Why |
|----------|-----------|-----|
| `shell_not_ready` | yes | The launch was withdrawn before the shell read it |
| `shell_exited` | yes | The shell ended before it took the launch, which was then withdrawn |
| `tool_missing` | yes | The shell took the launch and found no tool; a launch runs once |
| `agent_exited` | yes | The tool ended before agentop saw it; its exit status is kept |
| `agent_not_seen` | no | The shell took the launch, so the tool may still appear |
| `session_ended` | no | The tmux session went away while the tool was starting |
| `interrupted` | either | The starter was killed (a service restart); see 6.4 |
| `withdrawn` | yes | Another process (Relay, when a Worker is ended) withdrew the launch before the shell took it; the starter sees it at once rather than at the limit |
| `session_exists` | no | A tmux session of that name is in the way, and may run the tool |
| `not_prepared`, `refused` | yes | Nothing was typed |

"Confirmed" means nothing agentop started runs, and nothing of that launch can still start. Missing tool detection no longer reads the screen: a startup file that prints `command not found` for something else does not fail a start.

### 6.3 Evidence

A failure keeps, in `failure.evidence`: the stage reached, seconds spent in each stage, both limits, the shell, the processes seen under the shell during the shell stage and for how long (`slow`, a script by its own name, such as `pyenv-rehash`), what still ran at the limit (`running`), the exit status, and the pane's last 15 lines (wrapped lines joined, the launch folder shortened to `<launch>`, at most 200 characters each with both ends kept, and secrets redacted, below). `remedies` names a known fix only where the evidence shows its cause: `pyenv-rehash` in a slow shell, or the pyenv message on screen, names the leftover lock `~/.pyenv/shims/.pyenv-shim`; a missing tool names where to put it on `PATH`.

The CLI prints the reason, certainty, stages, slow processes, fixes and last lines; the app's failed-session banner has them under a Details line, and offers Try again only for a confirmed failure. Relay shows them in status (`launch_failures`).

**Redaction.** A value is hidden (`[redacted]`, its name kept) when its name looks like a secret's: an assignment, a `name: value` pair, a JSON field or a `--flag value`, quoted values with spaces included, whose name contains `token`, `secret`, `passw`, `credential`, `auth`, `cookie`, `private`, `apikey`, or the part `key`, `pass` or `pat` (`OPENAI_API_KEY`, `MY_SERVICE_TOKEN`, `apiKey`, `db_pass`). Also hidden: everything after an `Authorization`, `Cookie` or `X-…-Key` header, a `Bearer` value, a `Basic` value, the password in `scheme://user:password@host`, a JWT (`eyJ….….…`), known token prefixes (`sk-`, `ghp_`, `ghs_`, `github_pat_`, `glpat-`, `xox?-`, `AKIA`, `AIza`) and any run of 40 or more token characters. When unsure it hides: `author: Ann` loses its value too. Ordinary startup lines stay readable: `command not found`, pyenv and nvm messages, `PATH=…`, paths and prompts. It cannot recognise a secret printed with no name and no known form, such as `echo hunter2`, or one under a name with none of those words (`DB_PW=…`).

**A total budget.** Starts inside `start_within(seconds)` share that budget between the shell and agent stages, counted from before the tmux session is made: each stage gets the smaller of its own limit and what is left, and `evidence.limits` records the limits that applied. Relay's Paxton and Fox start that way, within 30 s, because they start under Relay's state lock ([0_13_01_relay.md 7.7](0_13_01_relay.md#77-launches-that-do-not-start)).

### 6.4 Restarts

While a start runs, its record says `starting`, with the starter's process identity (`procid`, which a clock change does not move). The service, on boot, settles a `starting` record only once its starter has gone: an agent running in the session is adopted (`running`); a launch no shell has taken yet is withdrawn and recorded `interrupted`, confirmed; one the shell took is `interrupted`, uncertain unless the tool has already ended. A start the CLI is running while the service restarts is left alone.

A running session's record keeps `agent_identity` (the `/proc` boot ID and start ticks) beside `agent_started`. Whether its agent is gone is decided by that identity; a record from before it, with only the wall-clock start time, is judged by whether the tool still runs at that PID, so a clock step does not make a live agent look gone.

Measured with the fake agent on this machine, a start took 0.13 s (bash, zsh, sh) and 0.08 s (fish), against 0.28 s before: the stage polls are shorter.

## 7 Health after a start

Section 6 ends when a start succeeds, fails or stays uncertain. From then on, health says whether the running agent can go on. An attempt that never started has a launch outcome and no health; one that did start keeps its outcome and has health.

`core/status/health.py` decides, from one `Observation`, without reading or running anything itself. `core/status/observe.py` makes the observations, and each harness reads its own tool's screen (`Harness.read_screen`). Relay is the one user so far ([0_13_01_relay.md 6.2](0_13_01_relay.md#62-worker-health)). **Nothing here answers a dialog, types, stops or restarts**: health is only reported. Relay's recovery of Workers reads it and acts on proof of its own ([0_13_01_relay.md 7.10](0_13_01_relay.md#710-recovering-a-worker)).

| State | Means | `detail` |
|---|---|---|
| `active` | It works, or its turn is over and it waits for the next message | `working`, `background`, `idle`, `limit_over` |
| `waiting_permission` | A dialog is open that only a person should answer | `trust`, `imports`, `permission` (a tool call), `plan`, `question`, `sign_in`, `startup`, `other` |
| `quota_exhausted` | Its usage limit is reached; `resets` as shown, `resets_at` when that can be read | `usage_limit` |
| `possibly_stalled` | There is evidence that a turn stopped moving | `screen_frozen`, `turn_end_unreported` |
| `disconnected` | The agent cannot be reached any more | `agent_gone`, `session_gone`, `pane_dead` |
| `unknown` | The signals do not say | `not_observed`, `tmux_no_answer`, `no_screen`, `quiet_turn`, `unrecognised_screen` |

A health also has `evidence` (the signal, what it showed in fixed words ([7.4](#74-what-evidence-says)), and its time; the deciding one first), `observed_at`, `since` (when the state began, kept across restarts), and `sure`: `certain`, `likely` or `possible`.

### 7.1 Which signal wins

In this order; the first that applies decides:

1. The process, by its identity (`procid`): gone, or its PID taken by another, is `disconnected`, whatever else shows.
2. tmux: no answer is `unknown`; an answer without the session, or with a dead pane, is `disconnected`. If two listings of the same moment disagree, that is no answer.
3. An open dialog on the screen, over any hook.
4. A turn's own marks on the screen, over a hook that says done.
5. A usage limit. Its time over, it no longer counts. Words of a limit after a turn that ended with a normal `Stop` were printed by something else.
6. A hook that says the tool waits for input, unless the input line is back.
7. Work outside a turn (a shell, a subagent), then the input line, then the hooks alone.

| Signal | Says nothing after |
|---|---|
| A look at the process, tmux and the screen | 30 s |
| A hook alone, with no screen to confirm it | 120 s |
| Anything saved, for a reader | 60 s: then `unknown`, with the last health under `last` |

### 7.2 A quiet agent is not a stalled one

Long commands, long model turns, subagents and background tasks are quiet. So `possibly_stalled` needs one of:

- **`screen_frozen`**: the screen shows a turn with a running clock, the tool is known to redraw it every second (`Harness.ticks`: Claude Code and Codex, measured during model turns, commands and subagents), and nothing was printed for 3 minutes.
- **`turn_end_unreported`** (only `possible`): the hooks say a turn is under way, while the screen has shown an idle input line, no work and no background task, for 3 minutes.

A quiet turn without that evidence is `unknown`; Antigravity always is, as its redrawing was not measured. Silence alone is never a reason for attention.

### 7.3 Reading a screen

Agents quote prompts and limit messages, so words count only where the tool puts its own:

- A dialog **replaces** the input line at the bottom, or for Antigravity opens under it, and ends the screen with its key help. Quoted text has the input line below it, and a dialog that was left has a shell prompt after it.
- A limit is the tool's banner by the input line, or the conversation's **last** entry in the form the tool gives its errors.

A reset time without a date is the first such time after the message appeared, so yesterday's "11:30 AM" is over. The layouts come from real captures of Claude Code 2.1.327 and 2.1.358, Codex 0.180 and Antigravity 1.6.4; `tests/support/agent_screens/README.md` says how they were made, and the tests mark the synthetic ones. Antigravity's trust, approval and expired sign-in screens, Codex's plan question and Claude Code's "Trust this repository?" are synthetic. A new layout a tool brings reads as `other` or `unknown`, not as a wrong state.

### 7.4 What evidence says

Health is written to files, sent to other agents and shown in the app, and a screen can hold a secret: in a command to approve, a file name, a task's title, an error. So evidence **never quotes a screen**. `Harness.read_screen` gives what it recognised, without the text, and `core/status/health.py` puts it in words of its own:

- **A dialog**: its kind, and the tool's question if it is one of `WORDINGS`, a fixed list: `open dialog, approval of a tool call: Do you want to proceed?`. Where a question goes on with a name, `…` stands for it: `Do you want to overwrite …`.
- **A limit**: the tool's words from the same list and the reset time, which must read as a time: `You've hit your weekly limit · resets 7pm (UTC)`.
- **Anything else**: a turn under way, work outside a turn, or an idle input line. Which command, task or subagent is not said.

Redacting the text instead was tried first and leaked. The tools draw their own line breaks, so only the first line of a long key looks like one; a key cut by the pane's edge or by `…`, and a password with no known form, look like nothing at all.

`says` lets only such texts through, whatever a reader hands it. `Health.of` applies the same to a saved health, as earlier versions did quote the screen: the fixed words found in an old text are kept, else it reads `words from the screen, not shown as a secret could be among them`. State, `detail`, certainty and times never depended on the text.

What it costs: health does not say which command or file waits for approval. Look at the session for that. A question a new version of a tool words differently shows only its kind until `WORDINGS` has it.

A failed **start** is different: its evidence still quotes the pane, redacted (6.3).
