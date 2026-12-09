# Design

## Why the specs exist

agentop implements its ideas, mainly Relay, on top of common agent CLIs rather than a dedicated harness. To make Claude Code, Codex and Antigravity work for that purpose it uses many tricks and workarounds: typing into a terminal, reading a screen, hooks passed as launch flags. Some aren't officially supported, and they can stop working at any update. It has happened: between tmux 3.6 and 3.7, and between Codex CLI versions.

So the specs answer one question: **do the tricks that agentop's features rest on still work with the versions installed on this host?**

They test the low-level contract: the core library and the mechanisms under it. They are not system or end-to-end tests of agentop: the service, the API, the UI and the plugins are out of scope. Whether Relay plans well is not a spec's question; whether the prompt Relay types still arrives is. The Relay cases are the exception: they run the Relay plugin's loop, records, role files and commands to check the specified coordination scenarios with real CLIs.

## The tricks

| Trick | What an update could break | Case |
|-------|----------------------------|------|
| Start a CLI by typing its command into a tmux shell, then find its process by name | flags, the program's name, first-run dialogs | `lifecycle` |
| Type a prompt as a bracketed paste, then press Enter | how tmux pastes control characters; a CLI that takes Enter as part of the paste | `lifecycle` |
| Read from the screen that the input line is empty and idle: the prompt mark, dim placeholder text, the "esc to interrupt" footer | any redesign of the screen | `lifecycle` |
| Clear the context by pasting the CLI's slash command, guarded by a tmux `if-shell` condition | the command; tmux formats; a menu that swallows Enter | `lifecycle` |
| Quit with Ctrl-C, then `/exit` | either key or command | `lifecycle` |
| Add a hook at launch (`--settings` for Claude, `-c hooks...` for Codex) that records each event | the flags, the event names and their fields, hook trust | `signal-hook` |
| Have an agent read a file again after `/clear`, through the folder's `CLAUDE.md` and `AGENTS.md` | a CLI that no longer loads them after a clear | `clear-instructions` |
| Keep a Relay role through `/clear` with the project folder's `CLAUDE.md` and `AGENTS.md`, which send the agent back to its role skill | a model that doesn't follow them; Relay's role files or commands | `paxton-clear` |
| Let an agent clear itself: its command leaves a helper with tmux (`run-shell -b`), which waits for the hook's `Stop`, types `/clear`, then a prompt | tmux's `run-shell`; the hook's events; a prompt lost while the CLI redraws; a model that doesn't go on from its files | `handoff-clear` |
| Put a skill in the CLI's skills folder, and have the agent use it when a prompt names it | the folder, how skills are found and chosen | `handoff-*` |
| Know which session a shell command runs in from `$TMUX_PANE` | a CLI that cleans its tools' environment or sandboxes them | `handoff-*` |

Not covered yet: Relay's typing into a pinned pane while people are attached, the screen fallback for busy and idle, resuming a conversation, reading each CLI's transcripts, and Claude's remote control.

## Rules

1. **agentop's core acts, the specs' own tools check.** A case starts, prompts, clears and quits with `agentop.core`, then looks with `tools/tmux.py`, which uses nothing from agentop. The core's own answer is never the only evidence.
2. **The specs run no agentop service and no `agentop` command.** The command runs only inside an agent, in the handoff and Relay cases, since running it is what its instructions tell the agent to do.
3. **A case is a function of its harnesses**: `run(bench, harness)`, or `(bench, source, target)`. It names no harness. `cli.py` gets the installed ones from agentop and applies each function to every combination. A case that can't apply to a harness raises `Skip` with the reason.
4. **The spec doesn't help.** It sets up and sends the first prompt. What an agent has to do by itself, the spec only watches.
5. **Only the agent can have written the answer.** A prompt asks for two words to be joined, so the joined word on screen isn't the prompt's echo.
6. **Every wait is bounded**, and leaving a case always ends its processes and removes its sign-in copies.

## Layout

| Path | What it holds |
|------|---------------|
| `cli.py` | The list of cases, the combinations, the run's folder, the results |
| `cases/` | One module per group of cases |
| `tools/bench.py` | What a case works with: start a session, wait for a still screen, look for text |
| `tools/tmux.py` | The specs' own view of tmux |
| `tools/isolation.py` | Each CLI's state folder for one case, and its sign-in copy |
| `tools/sandbox.py` | Keeps the CLIs from writing outside the run's folder |
| `tools/processes.py` | Ending leftover processes |
| `tests/` | Tests of the tools, without agent CLIs |
| `docs/evidence/` | Reports on the earlier, `agentop`-command-driven specs |

## Isolation

Each run has a new folder with its own `.agentop` (`AGENTOP_HOME`), temporary files and private tmux server (`tmux -L spec`), so it can't meet a running agentop service.

Each case gives the CLIs new state folders (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `AGENTOP_GEMINI_DIR`) and copies in the sign-in if there is one, removed afterwards. Claude's and Codex's copies have no refresh token, as using it would sign you out; if the sign-in has expired, use the CLI once. Without a sign-in file the CLI signs itself in as it does in your own terminal: an API key, or a wrapper such as one for Bedrock that sets up the empty folder. Remote control is off. Panes run `/bin/sh` with a prompt the specs recognise.

With `bwrap` (Linux), tmux, and so every agent, runs where only the run's folder is writable, with a copy of `agy` mounted over the installed one: agy starts its updater whatever its settings say. Without `bwrap` the specs still run, and say that the CLIs aren't contained.

## Adding a case

Write the function in `cases/`, add it to `CASES` in `cli.py` with the number of harnesses it takes, and describe it in [test-cases.md](test-cases.md).
