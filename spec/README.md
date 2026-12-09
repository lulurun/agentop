# agentop specs

agentop builds its features, Relay above all, on ordinary agent CLIs (Claude Code, Codex, Antigravity) and tmux, not on a harness made for it. That takes many tricks, some of them not officially supported, and a new version of a CLI or of tmux can break them. The specs check that **the tricks agentop depends on still work with the versions installed on this host**.

Run it after a CLI or tmux update, or after changing the core or a harness.

It is an application of its own that uses agentop as a library. It runs no agentop service and doesn't touch a running one.

- [Design](docs/design.md): why it exists, the tricks and which case covers each, how it is built, how to add a case
- [Test cases](docs/test-cases.md): each case, step by step

## Running

From the repository root:

```bash
PYTHONPATH=src python spec/cli.py                    # this checkout's agentop, every case
python spec/cli.py                                   # the agentop installed in this Python
python spec/cli.py lifecycle signal-hook             # some cases, on every harness
python spec/cli.py lifecycle:codex handoff-reply:codex:claude   # single combinations
```

It exits 0 when nothing failed and at least one case passed. Relay combinations each launch several real agent sessions and take several minutes. Their acceptance requires three consecutive passes per case.

It needs tmux and at least one agent CLI that works when you start it in a terminal; for Antigravity, run `agy` once first to finish its setup. The cases use **real model turns** on your account, on each CLI's first standard model.

| Setting | Meaning |
|---------|---------|
| `--work-dir PATH` | Where each run's folder goes (default `~/.agentop/.spec`) |
| `AGENTOP_SPEC_MODEL_<TOOL>` | Another model, such as `AGENTOP_SPEC_MODEL_CODEX` |
| `AGENTOP_SPEC_STARTUP_TIMEOUT`, `_RESPONSE_TIMEOUT`, `_ROLE_TIMEOUT`, `_CONTROL_TIMEOUT` | Seconds to wait for a start (60), an agent's answer (120), a Relay role's turn (300), and anything else (30) |

## After a failure

The last line names the run's folder. A failed case's folder in it has `screen-<session>.txt`, with secrets redacted; a `signal-hook` case that got as far as `Stop`, or a `handoff-clear` one that got its last reply, has `events.jsonl`. A run's folder is named by the time it started, such as `run-20261207-194012`. Each run starts by deleting the oldest ones, so the last 5 are kept, itself included: copy out what you want to keep longer.

`kill -9` skips the cleanup, which can leave copied sign-in files in the case's `cli/` folder: delete it.

## Testing the specs' own tools

`PYTHONPATH=src python -m pytest -c /dev/null --rootdir spec spec/tests` runs without any agent CLI.
