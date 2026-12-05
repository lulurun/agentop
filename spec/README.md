# Behavior specs

Put core specs in `spec/test_*.py` or subdirectories of `spec/` outside
`spec/plugins/`. Put plugin specs in `spec/plugins/<manifest-id>/test_*.py`
or below it. Use pytest test functions and fixtures. The regular pytest
invocation from the repository root collects `tests/`. Run this suite
explicitly with [`agentop spec`](../docs/0_08_cli.md#4-spec).

## Workspace and isolation

`agentop spec` runs pytest in `<data-dir>/.spec`, normally `~/.agentop/.spec`.
Use `--work-dir PATH` after `spec` to select a different workspace. Relative
paths are resolved from the invocation directory. The spec definitions and
pytest configuration stay in the checkout.

Pytest and its descendants receive an absolute `AGENTOP_HOME` pointing to
`<workspace>/.agentop`. They use the checkout's Python source with bytecode
writes disabled and keep the caller's OS `HOME`. The runner uses bundled
plugin definitions, so a spec that needs extra Agentop plugins can set their
paths within the scenario. Declare any pytest plugins explicitly in the spec
configuration. On a cold checkout, use
`PYTHONDONTWRITEBYTECODE=1 agentop spec` to also suppress Python's initial
imports of the CLI entry point before the runner starts.

Use the `agentop` fixture to run the source CLI from the selected workspace.
It supplies `--data-dir <workspace>/.agentop`, captures stdout and stderr,
takes a `timeout` in seconds, and returns a `CompletedProcess`. Pass
`check=False` when asserting a nonzero exit status. The `spec_workspace`
fixture gives the absolute workspace path.

Each invocation gets a fresh `run-*` directory inside the workspace for
pytest's temporary files and cache, subprocess temporary files, and the
private tmux socket location. Use `tmp_path` for scenario files and capture
logs there so they remain available after failures. The runner sets
`TMUX_TMPDIR` and `AGENTOP_TMUX_SOCKET`. Use `agentop.tmux.argv(...)` or
`tmux -L "$AGENTOP_TMUX_SOCKET"` to select that server. For a scenario
that starts a session, pass a workspace directory as its `--cwd`.

## Writing scenarios

The scaffold contains no live scenarios. When adding a scenario:

- Launch the real agent CLI through tmux and exercise Agentop through its
  normal entry points. Declare the required CLI, authentication and any
  model usage so people can prepare before running it.
- Use the isolated workspace and private tmux server. Use only sessions
  created by that spec. Configure any external agent CLI's writable data
  paths beneath the workspace.
- Bound startup, subprocess calls and waits for each observable condition.
  On failure, preserve the pane capture and relevant command output or
  logs before teardown. Keep credentials out of failure artifacts.
- Use fixture teardown or `finally` to terminate the launched processes and
  stop the private tmux server on success and failure. Keep failure artifacts
  in the workspace.

Review the existing `tools/` probes for migration once scenarios are defined.
In particular, `tools/test_actor.py` uses dialogue-specific parser, status and
orchestrator code. Review those dependencies before deciding where it belongs.
