# Sessions: models and tidying

How agentop learns which models each installed agent tool supports, the owner's default model for each tool, how Relay's recommend picks a tool and model, and how Sessions (the `default` project) closes sessions left idle. Where it sits in agentop is in [0_00_design.md section 4.7](0_00_design.md#47-models-and-tidying).

## 1 What was decided

- **The models are each tool's own list (2026-12-03).** A hardcoded roster went stale (agy's Gemini 3.8 had become Gemini 4 Hydrogen). agentop asks each installed tool, without sending a prompt, and keeps the answer in `~/.agentop/harness_catalogue.json` ([section 2](#2-the-catalogue)).
- **Tidying is code, on a timer.** A session idle for `idle_hours` is closed. Closed sessions are in History and resume as before.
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

`agentop relay fox execute ACTION --tier T` and `paxton consult` use the chooser (`plugins/relay/chooser.py`). `--tool` or `--model` override it: nothing is read and the choice is deterministic. Otherwise the evidence is gathered before the state lock (`plugins/relay/quota.py`), and the chosen tool is the first listed model of the tier on:

1. **Available providers only.** A tool is left out, with the reason, when it isn't installed, the protected launch gate refuses it (Antigravity), or Workers have no usable sign-in for it.
2. **Measured quota**, read now without a model turn: Codex `app-server` `account/rateLimits/read` (else the newest rollout's `rate_limits`), Claude `claude -p /usage`, Antigravity `agy usage --json`. A reading is **unknown**, with a reason, when the read fails or is auth-gated, it is over 15 minutes old, a window has reset since it was taken, it belongs to another account than the Workers sign in with, or Workers use an API key. A limit scoped to some models counts only for them. 90% or a provider refusal is **exhausted**; among measured tools, one in a clearly lower 20-point band is preferred.
3. **Observed history** rotates among the rest, unknown quota included, over the project's last 24 hours: a failed launch in the past hour with no success since goes last; then fewest admissions; then least metered noncached tokens (only when every candidate's samples are all measured); then least recently chosen; then codex, claude, antigravity. Unknown is never given a percentage, and token counts are never turned into one.

When every provider of the tier is exhausted or none lists a model of it, the nearest tier with room is used and the reason says so; with no room anywhere, the lowest measured use. The reason and the full basis are kept on the Worker (`selection_basis`, shown by `agentop relay status W1`), with a `provider.quota-observed` event per provider; accounts appear only as hashes. History is per Relay project, and quota is read per hire with a 20-second bound on each command.

## 5 Tidying

On a check every minute, for the `default` project's counted sessions that agentop started (`ops.close_idle`): a session's last activity is the last output in its agent's window (tmux's `window_activity`), the signal the Waiting for input plugin reads. One with none for `idle_hours` is stopped, and moves to History. A screen that keeps redrawing (a clock, Codex's warnings) counts as active, so tidying errs towards keeping.

`idle_hours` is read from `~/.agentop/state/start.json`: default 24, and 0 turns idle closing off. The app has no control for it; edit the file.
