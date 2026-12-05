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
