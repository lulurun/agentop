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

`agentop relay fox execute ACTION --tier T` uses the chooser (`plugins/relay/chooser.py`), on the listed models: for the tier, the candidates are that tier's first listed model on each installed tool, ranked by quota (the highest `used_percent` of the tool's windows, `harnesses.quotas()`; at 90% or more last; otherwise lower use first when two tools differ by 20 points or more), ties going codex, claude, antigravity. An unknown quota counts as 50%.

## 5 Tidying

On a check every minute, for the `default` project's counted sessions that agentop started (`ops.close_idle`): a session's last activity is the last output in its agent's window (tmux's `window_activity`), the signal the Waiting for input plugin reads. One with none for `idle_hours` is stopped, and moves to History. A screen that keeps redrawing (a clock, Codex's warnings) counts as active, so tidying errs towards keeping.

`idle_hours` is read from `~/.agentop/state/start.json`: default 24, and 0 turns idle closing off. The app has no control for it; edit the file.
