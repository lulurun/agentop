# Behavior specs

Put core specs in `spec/test_*.py` or subdirectories of `spec/` outside
`spec/plugins/`. Put plugin specs in `spec/plugins/<manifest-id>/test_*.py`
or below it. Use pytest test functions and fixtures. The regular pytest
invocation from the repository root collects `tests/`. Run this suite
explicitly with [`agentop spec`](../docs/0_08_cli.md#4-spec).

The scaffold contains no live scenarios. When adding a scenario:

- Launch the real agent CLI through tmux and exercise Agentop through its
  normal entry points. Declare the required CLI, authentication and any
  model usage so people can prepare before running it.
- Create a disposable workspace, Agentop state directory and private tmux
  server or socket. Use only sessions created by that spec.
- Bound startup, subprocess calls and waits for each observable condition.
  On failure, preserve the pane capture and relevant command output or
  logs before teardown. Keep credentials out of failure artifacts.
- Use fixture teardown or `finally` to terminate the launched processes and
  remove the disposable tmux server and temporary state on success and failure.

Review the existing `tools/` probes for migration once scenarios are defined.
In particular, `tools/test_actor.py` uses dialogue-specific parser, status and
orchestrator code. Review those dependencies before deciding where it belongs.
