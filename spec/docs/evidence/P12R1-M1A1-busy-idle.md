# P12_M1A1-1 round 2: contained busy/idle specs

## Result
All three CLIs passed idle -> busy -> idle in one run (`b2/r3`, 163.56 s) with the normal production
`agentop serve` (catalogue refresh included) under kernel-enforced containment. Not self-accepted.
Source: `6768d56` on local `spec`, on top of round 1's `3256097` and `0fb2982`. No push, release, restart,
rollback, extra worktree, delegation or role clear. `b2` = `~/.agentop/.spec/b2`.

## Changes for the round 1 review
- `AntigravityAgentCli.list_models` passes `--gemini_dir` when AGENTOP_GEMINI_DIR is set.
- `--version` needed no change: probed in a sandbox with an empty tmpfs over `~/.gemini`, `agy --version`
  (with and without the flag) wrote no file there, in `~/.cache/antigravity` or in the moved folder.
  `agy models` with the flag wrote only the moved folder, and spawned the updater.
- The monkeypatched `SERVE` is gone.
- `spec/containment.py` (bwrap): `serve` and the private tmux server (hence every pane) see `/` read-only;
  only the spec workspace is writable; `/tmp` is a workspace folder; `/dev` is private;
  DBUS_SESSION_BUS_ADDRESS is unset; a workspace copy of `agy` is bind-mounted over `~/.local/bin/agy`, so
  discovery and launch run the copy. HOME is unchanged. The `agentop start/send/list/stop` client
  processes run uncontained; they only talk to that tmux server and service.
- Each case before launch: writes to HOME, `~/.gemini`, `~/.cache`, `/usr/local`, `~/.local/bin` refused,
  and the host path resolves to the copy's inode. After launch: the agent is in another mount namespace;
  Antigravity's `/proc/<pid>/exe` is the copy. At teardown: host binary inode/mtime/size/sha256 unchanged.
  (evidence.json redacts the long sha; the comparison is on the raw values.)
- Agy's own updater, in the contained sessions' logs: `Directory /home/lulurun/.local/bin is not fully
  accessible (readable: true, writable: false), skipping update`.
- A real replacement could not be forced (AGY_CLI_VERSION_OVERRIDE did not make the updater download), so
  containment rests on the read-only mounts and the tests below, not on an observed blocked download.
- Second Claude defect, found by the first contained run: the NO_COLOR placeholder can also appear with the
  terminal's own cursor, i.e. with no styling at all. `claude.py` now accepts `Try "..."` unstyled only when
  the capture has no colour codes. Why Claude switched cursor style is not established. Under NO_COLOR a
  typed draft of exactly that form reads as empty.

## r3 proof (seconds from the command's start marker; command end = 20.0)
| CLI / model / version | sent | feed (state source/event @ s) | assistant record | tool call / token | longest still screen in command |
|---|---|---|---|---|---|
| claude / claude-haiku-5-5 / 2.1.337 | -1.9 | idle hook SessionStart @-5.2; working UserPromptSubmit @-0.8; working PreToolUse @1.3; working PostToolUse @20.4; done Stop @22.5 | 20.8 | toolu_019q7X5GtBt9H9LvSsqYg3yy / DONE-336f4023bb | 0.6 s |
| codex / gpt-6-luna / 0.174.0 | -4.5 | done screen @-7.5 (initial); working screen @-3.2; working UserPromptSubmit @-1.1; PreToolUse @1.0; PostToolUse @20.2; done Stop @24.4 | 22.8 | call_f3e1f0a9ff4f4801bdcdf8b4896ea297 / DONE-8d094b198e | 1.0 s |
| antigravity / gemini-4-hydrogen-low / 1.5.25 (catalogue input says 1.5.24) | -5.2 | done screen @-8.3 (initial); working screen @-4.0; done screen @32.2 | 19.1 (whole-second timestamp; token on screen 6.9 s after end) | 1:0 / DONE-9b8f4beaa6 | 7.8 s, with `task(s)` footer; feed stayed working |

Production feed, no gap in `working` through each command; same agent PID alive and input empty at the end.
Service refresh: the tool under test `ok` in each case. In the claude and codex cases antigravity is
`error: Please sign in` (their isolated Gemini folder has no token), which is expected.
Evidence: `b2/r3/run-tc5s_ixi/pytest/test_busy_idle_{claude,codex,antigravity}_0/`.

## Retained runs (round 2)
- `b2/r1/run-gzgasft3`: antigravity and codex passed; claude failed on the unstyled placeholder.
- `b2/r2/run-3bq5ei4t` (+ `b2/samples-r2.txt`): targeted claude rerun, same failure, input line sampled.
- `b2/l1/run-89celc74`: lifecycle spec, claude only, passed. Codex/antigravity lifecycle and the send matrix
  were not rerun.
- Round 1 runs under `b1` are retained; its r2 antigravity pass stays invalid.

## Commands and regressions
- `sh b2/run.sh <abs workspace> ["-k claude"]`: `spec_runner._run_pytest` on `spec/test_busy_idle.py`,
  NO_COLOR=1, TMPDIR in b2. Lifecycle: `sh b2/run-life.sh <abs workspace> "-k claude"`.
- Full `tests/`: 964 passed, 1 failed (known baseline `test_track.py` closed.json case).
- New: model discovery uses the moved folder; containment test with a fake tool (in-place write and rename
  over the binary cannot change it); both placeholder forms and the colour-mode draft. Ruff clean on new files.

## Cleanup and production state
All cases `cleanup: clean`; no b2 processes, copied auth or binary copies remain. Stale tmux socket files remain.
Empty `/tmp/agentop-1000-*` folders created by unit tests' long-path fallback were removed.
Hashes in `b2/prod-before.sha256` all unchanged after the runs: agy binary
(f3eb9b40b736feb411c086e41f2bb314af91470c60d4fe1973125482f983e449), real updater status, gemini
settings/token, outer catalogue, agentop config, codex and claude files. The only real `~/.gemini` file
written during the runs was the log of the host's long-running agy process.

## Remaining
- Historical, not reverted: the host agy 1.5.24 -> 1.5.25 update at 15:35:40 during round 1, and logs/cache
  written to the real `~/.gemini` then. Owner decides on any rollback.
- **The lifecycle and send specs are not contained**: their agy sessions can still update the host binary
  (also true of round 1's lifecycle run). Suggest applying `containment.py` to them.
- The running host service still has the old `list_models` until it is restarted by the owner.
- Linux and bwrap only. Round 1's Antigravity limitation stands: a background task left running reads busy.

## Source hashes
    20b25282b24af00493084587e42f1e811ebb721bc3871369f755bea577de4c35  spec/containment.py
    1119a539cd563df777d52268316bcb31e0d22ff0790808b7251d72f31e3cdf65  spec/test_busy_idle.py
    58411ebd325c9ba451304cbe6002df31abc7bb833eb4922046099f00028f6bde  src/agentop/agentclis/antigravity.py
    5c2c543ffd75375f64b211f492e9ff9f9dc997105ea8d45fe81cd40f262e4567  src/agentop/agentclis/claude.py
    947936e2cd2e078d82e3cef106388b5e2956b1d2c6cedd8b38924c9f01c1af4c  src/agentop/plugins/attention/__init__.py

---

# Round 1 (superseded where round 2 differs; kept as history)

## Result
All three installed CLIs passed idle -> busy -> idle in one run (r3, 149.54 s) on the final production
and spec code. Not self-accepted. Source commit: `32560972ccf9d92e007e86553528d9835f02303b` on local `spec` (parent 2d8893d).
After r3 only `tests/` changed (one unused noqa removed). No push, merge, release, restart, worktree,
delegation or role clear.

## What was added
- `spec/test_busy_idle.py` (one case per installed catalogue entry), `spec/status_support.py`.
- Detector: the production `attention` plugin inside an isolated `agentop serve` (free port, only that
  plugin on), read from its `state/attention/feed.sock` by a persistent subscription. Hooks and screen
  rules are production code. Session control: `agentop --data-dir <ws>/.agentop start/send/list/stop`.
- Mapping: idle = `idle` or `done`; busy = `working`; `input` fails; `unknown` is not initial idle.
- Docs: `spec/README.md`, `docs/0_12_05_attention.md`.

## Defects found and fixed
1. Antigravity false idle. agy backgrounds the command, shows `? for shortcuts · 1 task(s)` and a still
   screen; the feed published `done` before the command ended (r1: 2.3 s early; r2: 2.5 s early).
   Fix: `AgentCli.busy(screen)`, Antigravity override, attention watcher never turns a screen that shows
   work into `done`.
2. Claude 2.1.337 under NO_COLOR: placeholder `Try "…"` has no dim styling, so input readiness read it as
   a draft (r1 Claude timed out before any prompt). Fix in `claude.py`.
- Spec defects fixed after retained failures: r1 Antigravity compared whole-second transcript time with a
  sub-second marker; the first end margin (3 s) let an early `done` pass, so **r2's Antigravity "pass" is
  not valid proof**. The window now runs to the command's end.

## r3 proof (seconds relative to the command's own start marker; command end = 20.0)
| CLI / model / version | sent | feed transitions (state source/event @ s) | assistant token | tool call | distinct screens in window |
|---|---|---|---|---|---|
| claude / claude-haiku-5-5 / 2.1.337 | -2.3 | idle hook SessionStart @-5.5; working UserPromptSubmit @-1.3; working PreToolUse @0.8; done Stop @22.1 | 20.7 | toolu_01KLUGqjzjDJDqNiFFZ8qSSi | 33 |
| codex / gpt-6-luna / 0.174.0 | -5.4 | done screen @-8.5 (initial); working screen @-4.1; working UserPromptSubmit @-2.0; working PreToolUse @0.1; done Stop @21.4 | 20.9 | call_eb1d9cf7741b4cacb8fd033860b3fd8a | 31 |
| antigravity / gemini-4-hydrogen-low / 1.5.24 as catalogued (binary now 1.5.25) | -5.4 | done screen @-8.6 (initial); working screen @-4.3; done screen @27.7 | 19.5 (whole-second record; token on screen 2.4 s after end) | 1:0 | 21 |

- Antigravity stationary screen: 7.0 s with no change inside the command (idle footer, `1 task(s)`);
  the feed stayed `working`.
- Codex/Antigravity "initial idle" is screen-derived `done` (startup redraw settled), with an empty input line.
- Each case also asserts: one completed shell call naming the case's probe script, script ran >= 19.5 s,
  exact assistant-role token, new idle held 6 s with `since` >= end, same agent PID alive, input empty.
- One controlled transition per CLI; `since >= end` excludes stale state.

Evidence (observations, hook events, markers, tool command, reply record, screens.txt, service.log):
`~/.agentop/.spec/b1/r3/run-1_91a_35/pytest/test_busy_idle_{claude,codex,antigravity}_0/`.

## Retained runs
- r1 `b1/r1/run-arj4ls3k`: codex passed; claude failed (defect 2); antigravity failed (timestamp check; also shows defect 1).
- r2 `b1/r2/run-txovq9ld`: antigravity only; passed under the too-lax margin (see above).
- l1 `b1/l1/run-tud7qqfi`: existing lifecycle spec, 3 passed in 60.72 s after the adapter changes.
- Send matrix not rerun: `input_problem` changes only for the Claude uncoloured placeholder.

## Commands
`b1` = `~/.agentop/.spec/b1`. `sh b1/run.sh <abs workspace> ["-k antigravity"]` runs the spec runner's own
environment (`spec_runner._run_pytest`) on `spec/test_busy_idle.py` only, with NO_COLOR=1 and TMPDIR in b1.
Lifecycle: `sh b1/run-life.sh <abs workspace>`. The normal `agentop spec --target core` also collects it
(not run as a whole here).

## Regressions
- Full `tests/`: 962 passed, 1 failed:
  `test_track.py::test_only_the_coordinator_closes_once_no_task_is_open_and_create_loads_the_folder_again`,
  which also fails with `src/` stashed (known baseline).
- The 4 new detector/adapter tests fail without the source fix and pass with it.
- Final focused set (attention, signals, clear, spec_*): 95 passed. Ruff clean on the new files.

## Cleanup
Every case recorded `cleanup: clean` (session stopped, service ended, private tmux server killed, marked
processes reaped, copied auth removed, signal files removed after copying their events into evidence).
No b1 processes or auth copies remain. Stale tmux socket files remain in the run folders.

## Isolation failures and side effects (please check)
- **The host's `agy` binary was updated 1.5.24 -> 1.5.25 (mtime 15:35:40) during r1.** The first `serve`
  ran its startup catalogue refresh; `agy models` ignores AGENTOP_GEMINI_DIR, so it ran against the real
  `~/.gemini` and agy spawned its updater; real `updater/update_status.json` says "Update successful".
  r1 and r2 both wrote logs/cache there (cli-20261205_1535*..1538*). Not reverted.
- Fix in the harness only: it starts `serve` with `the background catalogue refresh` stubbed. r3 added no
  such log and left the binary's mtime unchanged. The product bug (antigravity `list_models` lacks
  `--gemini_dir`) is **not fixed**: out of scope, suggest backlog.
- AGY_CLI_DISABLE_AUTO_UPDATE does not stop agy spawning its updater even in isolated sessions.
- Unit tests (not the specs) created empty `/tmp/agentop-1000-*` socket folders (product long-path
  fallback); empty ones newer than this task's start were removed. Two small edit scripts were briefly
  written in the session scratchpad under /tmp, then deleted.

## Production files (sha256 before vs after, list in b1/prod-before.sha256)
Unchanged: outer harness_catalogue.json, agentop config, codex auth/config, claude settings/credentials, other listed
files. Changed: `antigravity-oauth-token` (mtime 15:40:55, matching the hourly refresh logged by the host's
long-running agy process since Nov 18).

## Limitations
- An Antigravity background task left running (e.g. a server) now keeps the session `working`.
- The screen rules depend on current CLI wording.
- Screen-only idle lags: Antigravity `done` arrived 7.7 s after the command ended.
- The spec's workspace path must keep the feed socket inside it (asserted).

## Final source hashes
    e90085fcd0f323f15a17803f68a8590698ccb4e926ed1ee4e462db304bfb75b0  spec/test_busy_idle.py
    a51c8620c3262ceb57fdfa7a671cc7a95be514250e491cce483f2b71bdddeacc  spec/status_support.py
    947936e2cd2e078d82e3cef106388b5e2956b1d2c6cedd8b38924c9f01c1af4c  src/agentop/plugins/attention/__init__.py
    9b0c08e730d927baef9e3c438d3ea68fa34a75dae743854d1fde8469330bf76c  src/agentop/agentclis/base.py
    7f2aa77716f313a7f9d76763d41a7361b53af3610a245e1edf09af7a115116e3  src/agentop/agentclis/claude.py
    b6736dd255de7b0712ac86849cc8a092fce53e35f27d387c98a34f59d39fb720  src/agentop/agentclis/antigravity.py
