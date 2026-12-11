# Test cases

| Case | Harnesses | The contract |
|------|-----------|--------------|
| `lifecycle` | each | The core can start, prompt, clear and quit the CLI |
| `signal-hook` | each with a hook (Claude, Codex) | The hook given at launch runs and records the turn |
| `clear-instructions` | Claude, Codex | After `/clear`, the CLI still has the folder's `AGENTS.md`, and reads the skill file it names again |
| `paxton-clear` | Claude, Codex | After `/clear`, Relay's Paxton follows its current skill and goes on as Paxton |
| `handoff-one-way` | Claude and Codex, in both orders | Asked to hand off, an agent uses the handoff skill to have another do a task |
| `handoff-reply` | the same | The task's result comes back to the first agent |
| `handoff-clear` | the same | The first agent saves that result in a file, has itself cleared, and goes on from its instructions and the file |

The cases for what Relay rests on leave Antigravity out. The mechanism cases have one skipped combination: Antigravity has no hook. Every case uses each CLI's first standard model. It starts its sessions with the core and waits until the CLI's banner has shown, the screen has been still for 3 seconds, and the core reads the input line as ready.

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

Setup adds a rule to Paxton's skill, in both copies: `PAXTON_SKILL.md` and the Paxton section of `AGENTS.md`, which the CLI reloads by itself after `/clear`. It then clears a real Paxton and sends the owner's request. The cleared Paxton must follow the new rule, so either copy will do; it doesn't have to open the file again. It plans and obtains the owner's explicit approval through the one permitted later owner answer. The new-plan record starts Fox and a Worker produces the file. The case checks the fresh conversation, the rule on screen, delegation and the actual result.

## Relay cases

These run the production role guidance and commands with a plugin loop in a separate process, without HTTP. A ready-made plan is setup; afterwards the case only watches, except the owner's answer in `relay-confirm-owner`. Every role and Worker uses the selected standard harness; the isolated catalogue excludes the others.

| Case | Evidence |
|---|---|
| `relay-loop` | Two dependent actions, separate Workers, Fox clears and rereads its skill between them, Paxton receives completion |
| `relay-parallel` | Independent Workers overlap; no clear after the first signoff, a clear after the last |
| `relay-push-back` | First round misses a criterion, same Worker corrects it, no intermediate Fox clear |
| `relay-confirm-owner` | Paxton asks with a recommendation and obtains an expert check; the owner's later answer reaches Fox |
| `relay-confirm-timeout` | A checked recommendation is sent after the two-minute deadline without an owner answer |
| `relay-switch` | Paxton receives an approved replacement in the initial setup prompt; it records it while a Worker runs, the old Worker is judged, and only the new plan starts afterwards |

Run relay-loop first. Each new Relay case must pass three consecutive times. Claude runs require available subscription quota; selecting `:codex` uses Codex for all three roles.

### Status of the Relay cases

As of 2026-12-08, on Codex CLI 0.174.0 and tmux 3.7c. The records of the runs are in [evidence/relay-redesign](evidence/relay-redesign/README.md).

| Case | Codex | Claude |
|---|---|---|
| `relay-loop` | 3 passes in a row | not run |
| `relay-push-back` | 3 passes in a row, on an earlier build | not run |
| `relay-confirm-owner` | 3 passes in a row | not run |
| `relay-confirm-timeout` | 3 passes in a row | not run |
| `relay-parallel` | **open**: 1 pass of the final case | not run |
| `relay-switch` | **open**: 1 pass | not run |
| `paxton-clear` with `new-plan` | **open**: stopped by the usage limit | not run |

Codex reached its weekly limit, which resets on 2026-12-10 at 17:14 JST. All these runs came before the fixes of 2026-12-08 to Relay's stuck states, which only unit tests cover so far. **Next: run every Relay case 3 times in a row on Codex with the fixed code, `relay-loop` first, then Claude once the owner agrees to spend its quota.**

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

## `handoff-clear`

The loop of Relay's Fox, without Relay: hand off, get the reply, save the progress, have itself cleared, go on. **The spec sends the first prompt, then only watches.**

It starts as `handoff-reply`, with session1's folder set up as in `clear-instructions`. Its `SKILL.md` also says what to do when another session sends a result: write it into `progress.txt`, run `agentop clear --after-turn --then "Continue from the recorded progress."`, and end the turn. Asked to continue, it replies with what the file says.

| Check | How |
|-------|-----|
| session1 saved the reply | `progress.txt` has the result |
| it was cleared after that | in the hook's events file, the turn that wrote the file ended before the first event of a new conversation |
| it was told to continue, once | the new conversation has one prompt |
| it read its instructions again | its reply there ends with the code from `SKILL.md` |
| it went on from its progress | the same reply has the result, which that conversation can only get from `progress.txt` |

An agent can't clear itself during its turn: the CLIs take `/clear` only when idle, and `/clear` starts no turn. So the command leaves a helper with tmux, which does both once the turn has ended.

Not covered: a turn that doesn't end in time, and a prompt that arrives before the clear (`tests/unit/agentop/core/test_session.py` has both).
