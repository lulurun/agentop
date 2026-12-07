# P11R1 M1A1: send-message spec matrix

Source commit: `fb13b69` (on `spec`, atop `7eb83f2`). Spec: `spec/test_send_matrix.py`; see `spec/README.md`.
Host CLIs: Claude Code 2.1.337, codex-cli 0.174.0, Antigravity 1.5.24.
Models (first light model of each in the outer catalogue): claude-haiku-5-5, gpt-6-luna, gemini-4-hydrogen-low.

All 12 cases passed live, over two runs of the working tree before the commit:

| Source → target | One-way | Reply |
|---|---|---|
| Claude → Codex | pass (A, 21.3 s) | pass (B, 27.0 s; failed in A) |
| Claude → Antigravity | pass (A, 21.2 s) | pass (A, 27.2 s) |
| Codex → Claude | pass (A, 23.9 s) | pass (B, 26.0 s; interrupted in A) |
| Codex → Antigravity | pass (A, 21.9 s) | pass (B, 28.9 s; failed in A) |
| Antigravity → Claude | pass (A, 24.7 s; again in C) | pass (A, 28.9 s) |
| Antigravity → Codex | pass (A, 26.1 s) | pass (A, 28.6 s) |

Runs under `~/.agentop/.spec/p11/`: probe `run-6323otb4`, A `run-ul2e329q`, B `run-rqejpjfv`, C `run-h3kkgard`.
Lifecycle cases passed 3/3 in each of the probe, B and C, and in A.

Failures kept, each diagnosed from transcripts before a rerun (all in the harness, none in `send`):

1. Probe, Antigravity → Claude reply: agy's command output is a `GENERIC` step and its `CommandLine` a JSON string; the parser missed both.
2. Probe, Claude → Codex reply: all four evidence steps passed, then the idle check waited for a banner that had scrolled away.
3. A, Claude → Codex and Codex → Antigravity reply: the instruction put ` .` after the command; the model ran it and `agentop` rejected the argument.
4. A, Codex → Claude reply: my outer 590 s shell timeout interrupted the run.

Differences between the committed source and what ran: after A, the instruction was reworded (command last; B and C use it, A's passes used the old wording);
after B, `spec/test_send.py` was renamed to `test_send_matrix.py` (name clash with `tests/`) with imports sorted (C ran it);
after C, the receipt's time field was renamed `written_at`, so older `evidence.json` files have an epoch time in a receipt step's `at`. The 12 cases were not all rerun on the commit.

## Round 2: Antigravity startup under NO_COLOR

Fox's run of `fb13b69` (`~/.agentop/.spec/fox11/live/run-wgn2li7l/`, kept) had three input-ready timeouts, all on Antigravity:
Antigravity → Claude one-way, Antigravity → Codex one-way, Claude → Antigravity one-way. These are failures of the round 1 source.

Cause, reproduced in isolated sessions: about 3 s after start, agy switches to auto mode and puts a mode placeholder in its empty input line.
It is normally grey (read as a placeholder). With `NO_COLOR=1` it has no styling, so the adapter read it as unsent text for good.
A case passed when the 3 s idle window finished before the placeholder appeared. `TERM=dumb` alone did not reproduce it.
The "Auto is now the default agent mode" notice did not by itself affect readiness.
That Fox's run had `NO_COLOR` set is an inference (the retained panes are plain text, and its tool environment wasn't observed).
Probe logs: `~/.agentop/.spec/p11r2/` (`dense*.log`, `dense-NO_COLOR.log`, `probe_*.py`). `dense-NO_COLOR.log` is from before the fix.

Fix, source `00351ba`: `AntigravityAgentCli.input_problem` treats the three exact mode placeholders (auto, plan, accept-edits) as empty
when unstyled. This also affects `agentop clear`. No timeout was raised and readiness is still required.
Send failures now also keep `failure-screen-escapes-<role>.txt`.

Live rerun on `00351ba`, `NO_COLOR=1`, `AGENTOP_SPEC_SEND_ONLY` naming these five, `agentop spec --target core --work-dir ~/.agentop/.spec/p11r2`
(`rerun-nocolor.log`, run `run-ndhf6dve`): 8 passed (5 send, 3 lifecycle). Each of the five agy logs shows auto mode set.

| Case | Result | Message / reply token | send calls src/dst | Cleanup |
|---|---|---|---|---|
| antigravity→claude oneway | pass, 26.0 s | MSG-473f90ba6d | 1/0 | clean |
| antigravity→codex oneway | pass, 24.9 s | MSG-4c61a4f2e6 | 1/0 | clean |
| claude→antigravity oneway | pass, 21.2 s | MSG-45db8ea9f0 | 1/0 | clean |
| codex→antigravity oneway | pass, 22.6 s | MSG-417580a183 | 1/0 | clean |
| codex→antigravity reply | pass, 31.2 s | MSG-4f70b3380e / RPL-ae5a5a14ee | 1/1 | clean |

Evidence: `~/.agentop/.spec/p11r2/run-ndhf6dve/pytest/<case folder>/evidence.json`.

Regressions on this source: 187 passed (the round 1 list plus `tests/test_project_relay.py`; `regression.log`). The new
placeholder test fails without the fix. `ruff check` on the adapter file reports 11 findings on lines this change didn't touch.
Afterwards: no leftover processes, tmux servers or copied auth; no remote-control records; hashes of the five round 1 files and
`nux_state.json` unchanged across the rerun.

Not rerun on `00351ba`: Claude → Codex reply (Fox interrupted it), both Codex → Claude cases (Fox didn't reach them), and the other
cases Fox or round 1 had passed. Their latest passes are from earlier source. There is still no single 12/12 run on one commit.

## Round 3: the reply source's prompt

Fox's run of `00351ba` under `NO_COLOR=1` (`~/.agentop/.spec/fox11r2/live/run-7w6vcd1d/`, kept): 10 passed, 1 failed.
Claude → Codex reply (`pytest/test_send_claude_to_codex_repl0/`) timed out waiting for `source-send-call`. The retained transcript shows
Claude answered only `OK`, with no tool call: the prompt opened with advice to answer a later message with OK and run nothing.
A harness prompt fault, not a transport failure.

Fix, source `c12868f`: the source gets only the immediate command (`send_support.instruction`), with a regression test.
The target's literal return command is unchanged. No retry was added. This also rewords the one-way prompt slightly.

Live rerun on `c12868f`: all six reply cases, `NO_COLOR=1`, `agentop spec --target core --work-dir ~/.agentop/.spec/p11r3` with
`AGENTOP_SPEC_SEND_ONLY` naming them (`rerun-reply.log`, run `run-lwvov0j3`): 9 passed (6 send, 3 lifecycle).
Case folders are under `~/.agentop/.spec/p11r3/run-lwvov0j3/pytest/`, each with `evidence.json`.

| Case | Result | Message / reply token | send calls src/dst | Cleanup | Case folder |
|---|---|---|---|---|---|
| antigravity→claude reply | passed, 33.0 s | MSG-4759a030b7 / RPL-468c6383c9 | 1/1 | clean | `test_send_antigravity_to_claud0` |
| antigravity→codex reply | passed, 29.7 s | MSG-43e890da5e / RPL-adf2aab665 | 1/1 | clean | `test_send_antigravity_to_codex0` |
| claude→antigravity reply | passed, 28.5 s | MSG-45dd90afb1 / RPL-15fd92b0e7 | 1/1 | clean | `test_send_claude_to_antigravit0` |
| claude→codex reply | passed, 28.2 s | MSG-49aab0db1c / RPL-9e3d9b58fc | 1/1 | clean | `test_send_claude_to_codex_repl0` |
| codex→antigravity reply | passed, 30.7 s | MSG-4589917943 / RPL-9085b132f9 | 1/1 | clean | `test_send_codex_to_antigravity0` |
| codex→claude reply | passed, 28.7 s | MSG-40ad8f0126 / RPL-82827eba92 | 1/1 | clean | `test_send_codex_to_claude_repl0` |

The call counts, from the retained transcripts, show one send by each agent: no retry and no recursive reply.
They are checked here, not asserted by the spec.

One-way cases were not rerun on `c12868f`. Their latest passes: Fox's round 2 run on `00351ba` for Antigravity → Claude,
Antigravity → Codex, Claude → Antigravity, Codex → Antigravity and Codex → Claude; Claude → Codex on `fb13b69`-era source
(round 1, and Fox's round 1 run). There is still no single 12/12 run on one commit.

Regressions on this source: 189 passed (`regression.log`), `ruff check spec tests/test_spec_send.py` clean.
Afterwards: no leftover processes, tmux servers or copied auth; no remote-control records.
Outer hashes (`outer-before.sha256`): unchanged except `~/.agentop/harness_catalogue.json`, rewritten at 14:27:15 during the run.
It differs from round 2's copy only in timestamps. The spec's processes use the isolated data folder; the likely writer is the running
service, which refreshes the catalogue on client loads, but this was not observed.
