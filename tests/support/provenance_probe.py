"""A pytest plugin (`-p`) that reports which agentop a child of the run imports."""

import json
import os
import subprocess
import sys


def pytest_sessionfinish(session):
    child = subprocess.run(
        [sys.executable, "-c", "import agentop; print(agentop.__file__)"],
        cwd=session.config.rootpath.anchor, capture_output=True, text=True, check=True,
    )
    print("PROVENANCE", json.dumps({"file": child.stdout.strip(), "path": os.environ["PYTHONPATH"].split(os.pathsep)}))
