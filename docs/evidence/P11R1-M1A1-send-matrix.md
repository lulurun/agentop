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
