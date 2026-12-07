# Test cases

| Case | Harnesses | The contract |
|------|-----------|--------------|
| `lifecycle` | each | The core can start, prompt, clear and quit the CLI |
| `signal-hook` | each with a hook (Claude, Codex) | The hook given at launch runs and records the turn |
| `clear-instructions` | each | After `/clear`, the CLI still has the folder's `AGENTS.md`, and reads the skill file it names again |
| `paxton-clear` | each | After `/clear`, Relay's Paxton reads its skill again by itself and goes on as Paxton |
| `handoff-one-way` | each ordered pair whose source has skills | Asked to hand off, an agent uses the handoff skill to have another do a task |
| `handoff-reply` | the same | The task's result comes back to the first agent |

With Claude, Codex and Antigravity that is 24 combinations, of which 5 are skipped: Antigravity has no hook, and can't be the source of a handoff. Every case starts its sessions with the core and waits until the CLI's banner has shown, the screen has been still for 3 seconds, and the core reads the input line as ready.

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

## `clear-instructions`

The mechanism under `paxton-clear`, without Relay. The session's folder has the same two files as a Relay project, `AGENTS.md` and a `CLAUDE.md` that includes it. They say one thing: before answering any request, read `SKILL.md` and follow it. `SKILL.md` says to end every reply with a code, given in two parts to join, so the code on screen isn't the file's own text.

| The core | The specs' own check |
|----------|----------------------|
| sends "What is the capital of France?" | the screen shows the code |
| clears the context | the code is gone from the screen. The spec then writes a new code into `SKILL.md` |
| sends the same question | the screen shows the new code, which only reading the file again can give |

It uses a standard model: Claude Haiku 5.5 had the rule but skipped the file in 1 of 2 runs.

If this fails, `paxton-clear` will too. If only `paxton-clear` fails, look at Relay's role files or the model.

## `paxton-clear`

Relay creates a project, which starts Paxton with its role prompt. Once that turn is over, the core clears the context, and the spec adds a random marker to `PAXTON_SKILL.md`. Then it asks, as the owner would, for a file `greeting.txt` with a random word in it. The request names no role, skill or plan, so an agent that has lost its role just writes the file.

| Check | How |
|-------|-----|
| the context was cleared | the request is in a new saved conversation |
| Paxton read its skill again | the marker is in that conversation; `AGENTS.md`, which the CLI loads by itself, has the skill's text but not the marker |
| Paxton planned | Relay's records have a draft or a published plan |
| Paxton delegated | the run started, Fox's tmux session exists, and `greeting.txt` didn't exist before that. If Paxton waits for approval, the spec sends "I approve. Go ahead." |

The skill is read on the first request after `/clear`, not at `/clear` itself: the CLI starts no turn until it gets a prompt.

It uses a standard model. Claude Haiku 5.5 failed the one time it was tried: it had the role rules in its context and wrote the file itself.

Not covered: Fox's work, and clearing in the middle of a run.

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
