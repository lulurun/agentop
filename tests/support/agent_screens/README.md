# Agent screens

Each `.ansi` file is a real `tmux capture-pane -e` of a real agent CLI, named `<tool><version>-<what it shows>-<size>`. The CLIs were Claude Code 2.1.358 and 2.1.327 (`claude327`), Codex 0.180.0 and Antigravity 1.6.4. They ran in a sandbox without a network, with an empty home, a made-up account and a mock of the model's API, so the limits and answers are the mock's and the layout is the CLI's.

Layouts nobody could capture that way are synthetic. They stand in `tests/unit/agentop/harnesses/test_screens.py`, marked as such.
