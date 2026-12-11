from __future__ import annotations

import os

import pytest

from agentop.service.v3 import service_control
from tests.support.manager import systemctl

__all__ = ["systemctl"]


def test_a_process_is_managed_only_if_it_is_the_units_main_process(systemctl):
    assert service_control.for_process(os.getpid()).name == "none"
    systemctl.pid.write_text(str(os.getpid()))
    assert service_control.for_process(os.getpid()).name == "systemd"


def test_restart_does_not_wait_for_its_own_death(systemctl):
    service_control.SystemdManager().restart()
    assert "--user restart --no-block agentop-test.service" in systemctl.calls()


def test_a_failed_command_is_reported(systemctl, tmp_path):
    (tmp_path / "systemctl").write_text("#!/bin/sh\necho no such unit >&2\nexit 5\n")
    with pytest.raises(service_control.ManagerError, match="no such unit"):
        service_control.SystemdManager().stop()
