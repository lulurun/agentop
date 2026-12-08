"""Where agentop keeps its own files.

Everything agentop writes lives under one folder, ~/.agentop:

    config.toml             settings you edit
    harness_catalogue.json  the agent tools on this host and their models (harnesses/catalogue.py)
    service.json            this service's name and token (mode 0600)
    state/                  what agentop rewrites as it runs: the sessions lock,
                            plugins.json, update-status.json, update.pid, after_turn/
    projects/<name>/        each project's folder; .project/ in it holds
                            project.json and its sessions.json
    logs/                   serve.log, update.log, after-turn.log
    plugins/<id>/           each plugin's own files: store.json from `api.store`,
                            and anything else under `api.data_dir`

New kinds of files go in one of these, not at the top.
"""

from __future__ import annotations

import os
from pathlib import Path

HOME_ENV = "AGENTOP_HOME"
DEFAULT_HOME = "~/.agentop"


def data_dir() -> Path:
    """The agentop folder. AGENTOP_HOME moves it, for tests and throwaway instances."""
    return Path(os.environ.get(HOME_ENV) or DEFAULT_HOME).expanduser()


def state_dir() -> Path:
    return data_dir() / "state"


def logs_dir() -> Path:
    return data_dir() / "logs"


def projects_dir() -> Path:
    return data_dir() / "projects"


def plugins_dir() -> Path:
    return data_dir() / "plugins"
