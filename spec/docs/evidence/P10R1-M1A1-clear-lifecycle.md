# P10_M1A1-1 (P10R1, with the queued P10R2 criterion): clear and the lifecycle spec

Branch `spec`, source commit `b793eb9` on top of `012da6d`. Not pushed. No release,
service restart, live role clear, extra worktree or delegation. Relay runtime
clearing code is unchanged. Not self-accepted.

## Criterion 1: `agentop clear <session> [--project NAME]`
- Reserved core command (`cli.py`), `ops.clear`: lookup and ambiguity as `send`; refuses
  unmanaged, read-only, no tmux, exited or non-foreground agent.
- Adapter-owned: `clear_command` (`/clear` for all three), `settle_command`, `input_problem`.
  `tmux.PromptPane.submit` pastes command and CR separately in one guarded tmux command.
  Adapted from the `9d5143b` idea; that commit's other changes were not imported.
- Typing lock held; nothing typed when busy, unsent draft or dialog, copy of another
  process's pane, or dead agent. No tool-name branch added to ops/tmux.
- Saved history is kept (checked live, below).
- Probes (disposable, isolated): the split submission cleared all three. Claude got a new
  sessionId and transcript, Codex a new thread, Antigravity logged a new conversation.

## Criterion 2: discovery
`spec/test_lifecycle.py`: one case per `installed: true` entry of the outer `harness_catalogue.json`
(`AGENTOP_SPEC_OUTER`, set by `spec_runner`), copied into `<workspace>/.agentop`. Missing,
invalid or zero-installed gives a failing case. An installed tool without an adapter or
binary fails. All Agentop actions use the `agentop` fixture (`--data-dir`).

## Criterion 3: live result
Command: `PYTHONDONTWRITEBYTECODE=1 agentop spec` (default workspace `~/.agentop/.spec`),
on the committed code. Exit 0, `3 passed in 60.16s`.
Log: `~/.agentop/.spec/p10r1-evidence/final-spec-run.log`.
Evidence: `~/.agentop/.spec/run-w_f1tvs1/pytest/test_session_lifecycle_*_0/evidence.json`
(Antigravity's folder is `..._antigra0`).

| Tool | Version / model | Agent, pane PIDs | Conversation before -> after | Stop and cleanup |
|---|---|---|---|---|
| claude | 2.1.337 / claude-haiku-5-5 | 3221557, 3221533 | 34ac44b3 -> 2f2c5fd8 | passed, clean |
| codex | 0.174.0 / gpt-6-luna | 3222125, 3222096 | 01a24405-5ce8 -> 01a24405-7de4 | passed, clean |
| antigravity | 1.5.24 / gemini-4-hydrogen-low | 3221024, 3221000 | a9a76ac0 -> f20585cb | passed, clean |

Each case checks: name, adapter match, recorded PID and start time, pane ancestry, cwd;
assistant-role replies; first exchange leaves the screen; same PID and pane after clear;
second reply in a new transcript without the first token, the old one still holding it;
after stop, agent and pane shell processes, pane and tmux session gone.
P10R2: the prompt is now `Use no tools. Reply with exactly: PONG-<nonce>`.

Waits default to 60 / 120 / 30 s (`AGENTOP_SPEC_{STARTUP,RESPONSE,CONTROL}_TIMEOUT`).

### Earlier live runs, failures included
| Run | Result | Cause and fix |
|---|---|---|
| run-r0hbw4jt | claude failed; others passed | placeholder read as a draft, remote control on |
| run-6mofufv7 | claude, codex failed | same placeholder; codex replied `PONG- two...` |
| run-5nv2l18h | 3 passed | |
| scratch workspace (copy in p10r1-evidence) | claude failed | replied words reversed; clear itself had worked |
| run-mceeibqd | 3 passed | |
| run-ywugi4q6, ljlkrrz2, 3_3dwozj | claude failed each; others passed | underscore prompt: Claude kept `_` (once with a space) |
| run-w_f1tvs1 | 3 passed | exact literal prompt |

The three underscore failures came from one loop that I ran without reading the first
transcript. That wasted model turns. No auth or quota blocker was met.

## Criterion 4: isolation and cleanup
- Per case: `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `AGENTOP_GEMINI_DIR` (new, passed as
  `agy --gemini_dir`), XDG folders, `CLAUDE_CODE_TMPDIR`, `/bin/sh` panes with no history,
  private tmux socket, own service port. `HOME` unchanged.
- Auth copies: Claude and Codex without refresh tokens. Antigravity's keeps its refresh
  token (access token lasts an hour). All removed in cleanup.
- Cleanup (stop, kill private tmux, reap processes marked with the case, delete auth) runs
  in `finally`; every failed run above recorded it (checked evidence reads `clean`).
- After the final run: no `.spec` processes, no auth files under `~/.agentop/.spec`.
  SHA-256 of outer catalogue, Claude credentials, Codex auth and config unchanged
  (`p10r1-evidence/production-state.sha256`).
- Initial probes ran in the session scratchpad under `/tmp`, outside the workspace. Their
  files, and a scratch spec workspace and baseline export there, are removed; the one
  failed run's evidence was copied to `p10r1-evidence`. Early regression runs also used
  pytest's default `/tmp` folders.
- Retained: the `run-*` folders in `~/.agentop/.spec`. They hold private transcripts and
  CLI logs that can include the account email. Delete when no longer needed.

### Owner action
Three disposable Claude sessions registered **claude.ai remote-control sessions** before the
fix (runs r0hbw4jt and 6mofufv7, and one manual probe). Their processes are gone; the
claude.ai entries may remain and can be removed there. Cause: `ops._launch_params`
overwrote `--no-remote-control` in the default project (fixed), and the account enables
remote control at startup (off in the isolated config).

## Criterion 5: regressions, docs
- `tests/test_clear.py`, `tests/test_spec_lifecycle.py` (no live CLIs; not live passes).
  With `test_spec_runner.py`: 49 passed.
- Full `pytest tests` with a short in-workspace `TMPDIR`: 935 passed, 1 failed:
  `test_track.py::test_only_the_coordinator_closes_once_no_task_is_open_and_create_loads_the_folder_again`,
  which also fails on an export of `012da6d`.
- One run with a longer `TMPDIR` also failed
  `test_status_feed.py::test_local_bridge_streams_subscribed_session`. It passed alone and
  in the next full run; cause not established.
- `ruff check spec` and the two new test files: clean. Existing files gained no findings.
- Docs: `docs/0_08_cli.md` (1.3b, 4), `spec/README.md`, `docs/0_00_design.md`.
- Fox independent verification: pending.

## Limits and notes
- `clear` reports that the command was sent; it does not check the effect.
- Busy detection reads each tool's footer text, so a CLI wording change would affect it.
- Noticed, not changed: the existing `draft()` used by Relay/Projects reads Codex 0.174's
  idle composer as a draft (the rule under it). `clear` uses its own tail pattern.
