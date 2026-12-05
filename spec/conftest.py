import os
import subprocess
import sys

import pytest

from agentop.paths import HOME_ENV


@pytest.fixture
def spec_workspace(pytestconfig):
    workspace = pytestconfig.invocation_params.dir
    if os.environ.get(HOME_ENV) != str(workspace / ".agentop"):
        pytest.fail("Run behavior specs through agentop spec.")
    return workspace


@pytest.fixture
def agentop(spec_workspace):
    def run(*args, timeout=30, check=True):
        return subprocess.run(
            [sys.executable, "-m", "agentop.cli", "--data-dir", str(spec_workspace / ".agentop"), *args],
            cwd=spec_workspace,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=check,
        )

    return run
