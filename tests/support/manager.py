from __future__ import annotations

import os
import stat
from types import SimpleNamespace

import pytest


@pytest.fixture
def systemctl(tmp_path, monkeypatch):
    """A systemctl that records its arguments and reports `MainPID` from a file."""
    log = tmp_path / "calls"
    pid = tmp_path / "pid"
    script = tmp_path / "systemctl"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> {log}\n'
        'case "$*" in *show*) '
        'echo LoadState=loaded; echo ActiveState=active; echo "MainPID=$(cat ' + str(pid) + ')";; esac\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("AGENTOP_UNIT", "agentop-test.service")
    pid.write_text("0")
    return SimpleNamespace(calls=lambda: log.read_text().splitlines() if log.exists() else [], pid=pid)
