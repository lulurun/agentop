"""The boundary in docs/0_02_core.md (2.3): the core depends on nothing above it, and the rest uses only what it exports."""

import ast
from functools import cache
from pathlib import Path

import agentop
from tests.support.boundaries import (
    check_core_depends_on_nothing_above,
    check_only_the_cores_interface_is_used,
    check_unresolved,
    within,
)
from tests.support.imports import scan

SRC = Path(agentop.__file__).parent
CORE = SRC / "core"
# What the core may import from the rest of agentop: data types and file helpers, nothing that uses the core.
CORE_MAY_USE = {"agentop.paths", "agentop.jsonfile", "agentop.procid"}
# Each CLI's Harness (agentop.harnesses) implements core.harness, and reads and types in tmux; harnesses wraps them.
IMPLEMENTS_HARNESS = {"harness", "conversation", "tmux", "transcripts"}
# Code that still reaches into the core's modules, from before agentop.core had an interface. It only shrinks:
# a file moved onto agentop.core comes off the list, and nothing new goes on.
STILL_REACHING_IN = {
    "agentop/ops.py": {'records', 'session', 'tmux'},
    "agentop/plugins/dialogue/actor.py": {'tmux'},
    "agentop/plugins/dialogue/cli.py": {'tmux'},
    "agentop/plugins/dialogue/model.py": {'records'},
    "agentop/plugins/dialogue/ops.py": {'session', 'tmux'},
    "agentop/plugins/input/__init__.py": {'harness', 'tmux'},
    "agentop/plugins/input/reception.py": {'transcripts'},
    "agentop/plugins/memory/messages.py": {'conversation'},
    "agentop/plugins/relay/delivery.py": {'status'},
    "agentop/plugins/relay/relay.py": {'records', 'tmux'},
    "agentop/plugins/viewer/__init__.py": {'conversation', 'transcripts'},
    "agentop/service/v3/common/plugins.py": {'history', 'status.feed', 'transcripts'},
}


# Found by the dependency scan of M1A1, not part of the older exceptions above. The older check recorded
# `from agentop.core.status import hooks` as the package `status`: that entry stands for these modules alone.
FOUND_BY_NEW_SCAN = {("agentop/plugins/relay/delivery.py", "status"): {"status.hooks"}}
# Also found by it: the lazy loader of agentop.core's
# interface. It loads only the modules its own _EXPORTS table names, all in the core.
FOUND_BY_NEW_SCAN_UNRESOLVED = [("agentop.core", "importlib.import_module(module)")]


@cache
def _tree():
    return scan(SRC)


def test_the_core_uses_nothing_above_it():
    check_core_depends_on_nothing_above(_tree(), CORE_MAY_USE)


def test_only_the_cores_interface_is_used_from_outside_it():
    check_only_the_cores_interface_is_used(_tree(), IMPLEMENTS_HARNESS, STILL_REACHING_IN, FOUND_BY_NEW_SCAN)


def test_the_core_hides_no_dependency_from_the_scan():
    check_unresolved(_tree(), ("agentop.core",), FOUND_BY_NEW_SCAN_UNRESOLVED)


def test_the_lazy_interface_names_only_modules_of_the_core():
    from agentop.core import _EXPORTS

    assert all(within(module, "agentop.core") for module in _EXPORTS)


def _imports_in_functions(path: Path) -> list[int]:
    lines = []
    for scope in ast.walk(ast.parse(path.read_text())):
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines += [n.lineno for n in ast.walk(scope) if isinstance(n, (ast.Import, ast.ImportFrom))]
    return sorted(set(lines))


def test_the_core_and_the_harnesses_import_only_at_the_top():
    paths = [*CORE.rglob("*.py"), *(SRC / "harnesses").rglob("*.py"), SRC / "ops.py"]
    inside = {path.relative_to(SRC).as_posix(): lines for path in paths if (lines := _imports_in_functions(path))}
    assert not inside, f"Import at the top of the file, not in a function: {inside}"


def test_the_cores_models_are_plain_data_that_import_nothing_of_the_core():
    assert not {i.target for i in _tree().imports
                if i.source == "agentop.core.models" and i.kind != "reference" and within(i.target, "agentop.core")}
