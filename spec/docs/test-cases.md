# Test cases

| Case | Harnesses | The contract |
|------|-----------|--------------|
| `lifecycle` | each | The core can start, prompt, clear and quit the CLI |
| `signal-hook` | each with a hook (Claude, Codex) | The hook given at launch runs and records the turn |
| `handoff-one-way` | each ordered pair whose source has skills | Asked to hand off, an agent uses the handoff skill to have another do a task |
| `handoff-reply` | the same | The task's result comes back to the first agent |

With Claude, Codex and Antigravity that is 18 combinations, of which 5 are skipped: Antigravity has no hook, and can't be the source of a handoff. Every case starts its sessions with the core and waits until the CLI's banner has shown, the screen has been still for 3 seconds, and the core reads the input line as ready.

## `lifecycle`

| The core | The specs' own check |
|----------|----------------------|
| starts a session | the tmux session exists, and the reported process runs under its pane |
| sends a prompt | the screen shows the prompt and the agent's answer |
| clears the context | both are gone from the screen, and the same process still runs |
| quits the agent | the pane is back at the shell's prompt with nothing running under it, and the tmux session is still there |
| | closes the tmux session itself |

## `signal-hook`

One prompt has the agent run a small script with its shell tool. The session's events file, read directly, must then hold exactly `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, in that order, all naming this tool and one conversation, with the script's own time between the two tool events.

Not covered: the events of permission prompts, questions, interrupts and failures, and the busy or idle state the core derives from the events.

## `handoff-one-way`

`cases/handoff_matrix.py`. session1 and session2 run different harnesses, each in its own folder. session2's folder has `task.sh`, which notes the pane it ran in and prints a random result. The handoff skill is installed in session1's isolated skills folder, and `agentop` is on both sessions' `PATH`, pinned to the run's agentop folder.

The spec sends one prompt, to session1: "Please handoff to session2: run the command `sh task.sh` in its current folder."

| Check | How |
|-------|-----|
| session1 used the handoff skill | the skill's body, which a CLI reads only to use it, is in session1's saved conversation |
| session2 got the task | its screen shows it under `[agentop send from default/session1]` |
| session2 did it | the task ran exactly once, in session2's pane |

**Say "handoff".** Asked to "tell session2 to…", Claude Haiku 5.5 skipped the skill in 3 of 13 runs and worked out `agentop send` from its help. With "handoff to session2: …" it used the skill in 16 of 16. Instructions that need the skill, such as a role's, should use that word.

## `handoff-reply`

The same, with "and return the result to me" at the end of the prompt. Then session1's screen must also show the result under `[agentop send from default/session2]`, and settle with an empty input line, so it was submitted.

Antigravity can be session2 only: agentop installs no skills for it.
