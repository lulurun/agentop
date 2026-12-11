import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support import REPO_ROOT
from tests.support.checkout import SRC, checkout_pythonpath


def test_the_checkout_src_goes_first_and_other_entries_stay():
    join = os.pathsep.join
    assert checkout_pythonpath(None) == checkout_pythonpath("") == SRC
    assert checkout_pythonpath("/a") == join([SRC, "/a"])
    assert checkout_pythonpath(join(["/a", SRC + os.sep, "", "/b", SRC])) == join([SRC, "/a", "", "/b"])


# One file of each tree, so either tree loads the shared conftest on its own.
@pytest.mark.parametrize("test_file", ["tests/unit/agentop/test_boundaries.py", "tests/integration/agentop/test_cli_hook.py"])
def test_children_import_the_checkout_over_the_callers_agentop(test_file, tmp_path):
    decoy = tmp_path / "decoy"
    (decoy / "agentop").mkdir(parents=True)
    (decoy / "agentop" / "__init__.py").touch()
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-s", "-n0", "-p", "no:cacheprovider",
         "-p", "tests.support.provenance_probe", test_file],
        cwd=REPO_ROOT, env={**os.environ, "PYTHONPATH": os.pathsep.join([str(decoy), SRC])},
        capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    seen = json.loads(next(line for line in run.stdout.splitlines() if line.startswith("PROVENANCE ")).split(" ", 1)[1])
    assert Path(seen["file"]) == Path(SRC) / "agentop" / "__init__.py"
    assert seen["path"] == [SRC, str(decoy)]
