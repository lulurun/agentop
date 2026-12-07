# Behavior specs

Put core specs in `spec/test_*.py` or subdirectories of `spec/` outside
`spec/plugins/`. Put plugin specs in `spec/plugins/<manifest-id>/test_*.py`
or below it. Use pytest test functions and fixtures. The regular pytest
invocation from the repository root collects `tests/`, not this suite.

## Running

The suite is an application that uses agentop as a library: it tests whichever
agentop its Python imports, and needs pytest. From the repository root:

```bash
PYTHONPATH=src python spec/cli.py                 # this checkout: core and all plugin specs
python spec/cli.py                                # the agentop installed in the venv
python spec/cli.py --target core                  # everything in spec/ outside spec/plugins/
python spec/cli.py --target dialogue              # one plugin, by its folder in spec/plugins/
python spec/cli.py --work-dir ./spec-run          # another workspace
```

It works from any directory. The core specs start every installed agent CLI
and send it real prompts, which uses your quota. Specs run one at a time
(`PYTEST_ADDOPTS` is cleared), whatever plugins you have enabled. The exit
status is pytest's, including 5 when a target has no specs.

## Workspace and isolation

`spec/cli.py` runs pytest in `~/.agentop/.spec`, or `.spec` under
`AGENTOP_HOME`. Use `--work-dir PATH` to select a different workspace. Relative
paths are resolved from the invocation directory. The spec definitions and
pytest configuration stay in `spec/`.

Pytest and its descendants receive an absolute `AGENTOP_HOME` pointing to
`<workspace>/.agentop`. They import the same agentop with bytecode
writes disabled and keep the caller's OS `HOME`. The runner uses bundled
plugin definitions, so a spec that needs extra Agentop plugins can set their
paths within the scenario. Declare any pytest plugins explicitly in the spec
configuration. Use `python -B spec/cli.py` to also keep the runner's own
imports from writing bytecode.

Use the `agentop` fixture to run the agentop CLI from the selected workspace.
It supplies `--data-dir <workspace>/.agentop`, captures stdout and stderr,
takes a `timeout` in seconds, and returns a `CompletedProcess`. Pass
`check=False` when asserting a nonzero exit status. The `spec_workspace`
fixture gives the absolute workspace path.

Each invocation gets a fresh `run-*` directory inside the workspace for
pytest's temporary files and cache, subprocess temporary files, and the
private tmux socket location. Use `tmp_path` for scenario files and capture
logs there so they remain available after failures. The runner sets
`TMUX_TMPDIR` and `AGENTOP_TMUX_SOCKET`. Use `agentop.core.tmux.argv(...)` or
`tmux -L "$AGENTOP_TMUX_SOCKET"` to select that server. For a scenario
that starts a session, pass a workspace directory as its `--cwd`.

## The session lifecycle spec

`test_lifecycle.py` runs one case per CLI marked `installed` in your
`harness_catalogue.json` (read only; run `agentop harness-catalogue refresh` yourself first):
`start`, a prompt and the assistant's reply, `clear`, a second reply in a new
conversation with the first still saved, then `stop`. A missing or invalid
catalogue, or one with no installed CLI, fails.

It needs each CLI signed in, Antigravity's first-run setup done, and it sends
two real prompts per CLI to the catalogue's first light model. Set
`AGENTOP_SPEC_MODEL_<TOOL>` to choose another, and
`AGENTOP_SPEC_STARTUP_TIMEOUT` (60 s), `AGENTOP_SPEC_RESPONSE_TIMEOUT`
(120 s) or `AGENTOP_SPEC_CONTROL_TIMEOUT` (30 s) to change the waits.

Each case moves the CLI's state into its temporary folder
(`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, and `AGENTOP_GEMINI_DIR`, which Agentop
passes as `agy --gemini_dir`), runs the pane in `/bin/sh`, and leaves `HOME`
alone. Sign-in files are copied there and removed afterwards. Claude's and
Codex's copies have no refresh token, so an expired sign-in fails until you
use the CLI once. Antigravity's keeps it, since its access token lasts an hour.

`evidence.json` in the case folder records the steps and cleanup; a failure
also leaves the redacted pane text. The harness is in `lifecycle_support.py`,
tested without live CLIs by `tests/test_spec_lifecycle.py`.

## The send spec

`test_send_matrix.py` has two cases for every ordered pair of distinct CLIs marked
`installed`: with Claude, Codex and Antigravity that is 6 pairs and 12 cases.
Fewer than two installed CLIs fails. Each case starts a sender and a receiver,
and the harness types one prompt, into the sender only:

| Case | What must be in the transcripts |
|------|---------------------------------|
| `<a>-to-<b>-oneway` | a's shell call running `agentop send` with its success line; b's user record that is exactly the message under a's `[agentop send from …]` line |
| `<a>-to-<b>-reply` | the same, then b's shell call sending a literal reply back, and a's user record of it |

A prompt that quotes the token, the assistant repeating it, tool output and a
command's exit status alone don't count. The agents run a per-case `agentop`
script in the case folder that runs the agentop under test with the run's `--data-dir`
and private tmux server. Models and timeouts are chosen as for the lifecycle
spec; a reply case is up to four model turns. To rerun only some cases:

```bash
AGENTOP_SPEC_SEND_ONLY=codex-to-claude-reply,claude-to-codex-oneway python spec/cli.py --target core
```

A case's folder holds both CLIs' state, `evidence.json` and, on failure, both
panes. The evidence readers are in `send_support.py`, tested without live CLIs
by `tests/test_spec_send.py`.

A run takes about 10 minutes. Interrupting it (a signal or an outer timeout)
skips the case's cleanup and can leave its copied sign-in files in the case
folder: delete them.

## The busy and idle spec

`test_busy_idle.py` runs one case per installed CLI, with the same catalogue,
models (first light model, or `AGENTOP_SPEC_MODEL_<TOOL>`), timeouts and
isolation as the lifecycle spec. It starts its own `agentop serve` on a free
port with only the `attention` plugin on, and records what that plugin
publishes on `state/attention/feed.sock`. Session control is the normal CLI;
no public command shows the status, so the harness reads the socket.

| Meaning | Agentop state |
|---------|---------------|
| idle | `idle` (hook: session started), or `done` (turn ended; a screen that went quiet) |
| busy | `working` |
| not accepted | `input`; `unknown` as the initial state |

One prompt has the agent run a script that writes a start time, sleeps 20 s and
writes an end time, then reply with a fresh token. The case needs idle before
the prompt; `working` from 3 s after the start until the end time, with no gap;
the token in an assistant record after that; and a new idle that holds for 6 s,
with the same agent process alive and its input line empty.

Claude and Codex report through hooks once a turn starts. Antigravity, and Codex
before its first prompt, are read from the screen. The workspace path must be
short enough for the feed's socket to stay inside it.

It needs Linux and `bwrap`. `serve`, with its normal catalogue refresh, and the
private tmux server run where only the workspace is writable, `/tmp` is a
workspace folder, and a copy of `agy` (about 320 MB, removed afterwards) is
mounted over the installed one: agy starts its updater even with
`AGY_CLI_DISABLE_AUTO_UPDATE` set. The lifecycle and send specs are not
contained this way, so their agy sessions can still update the installed `agy`.

A case's folder holds `evidence.json` (observations, hook events, the script's
times, the tool call and the reply), `screens.txt` and `service.log`.

## Writing scenarios

When adding a scenario:

- Launch the real agent CLI through tmux and exercise Agentop through its
  normal entry points. Declare the required CLI, authentication and any
  model usage so people can prepare before running it.
- Use the isolated workspace and private tmux server. Use only sessions
  created by that spec. Configure any external agent CLI's writable data
  paths beneath the workspace.
- Bound startup, subprocess calls and waits for each observable condition.
  On failure, preserve the pane capture and relevant command output or
  logs before teardown. Keep credentials out of failure artifacts.
- Use fixture teardown or `finally` to terminate the launched processes and
  stop the private tmux server on success and failure. Keep failure artifacts
  in the workspace.

Review the existing `tools/` probes for migration once scenarios are defined.
In particular, `tools/test_actor.py` uses dialogue-specific parser, status and
orchestrator code. Review those dependencies before deciding where it belongs.
