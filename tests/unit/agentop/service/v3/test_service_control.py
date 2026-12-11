from __future__ import annotations

import pytest

from agentop.service.v3 import service_control


def test_a_machine_without_systemctl_has_no_manager(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert service_control.for_process(1).name == "none"


def test_no_manager_refuses():
    with pytest.raises(service_control.ManagerError):
        service_control.NoManager().restart()
