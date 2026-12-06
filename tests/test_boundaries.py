"""The boundary in docs/0_02_core.md (2.3): the core depends on nothing above it, and the rest uses only what it exports."""

import ast
from pathlib import Path

import agentop

SRC = Path(agentop.__file__).parent
CORE = SRC / "core"
# What the core may import from the rest of agentop: data types and file helpers, nothing that uses the core.
CORE_MAY_USE = {"agentop.paths", "agentop.jsonfile", "agentop.results"}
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
    "agentop/plugins/project-relay/boundary.py": {'harness', 'session', 'tmux'},
    "agentop/plugins/project-relay/cli.py": {'tmux'},
    "agentop/plugins/project-relay/migration.py": {'records', 'tmux'},
    "agentop/plugins/project-relay/recovery.py": {'conversation', 'records', 'tmux'},
    "agentop/plugins/project-relay/relay.py": {'records', 'tmux'},
    "agentop/plugins/project-relay/workers.py": {'harness', 'records', 'session', 'tmux'},
    "agentop/plugins/projects/__init__.py": {'tmux'},
    "agentop/plugins/projects/checker.py": {'status.feed'},
    "agentop/plugins/projects/cli.py": {'records', 'status.feed', 'tmux'},
    "agentop/plugins/projects/wake.py": {'status.feed', 'status.hooks', 'status.monitor', 'tmux'},
    "agentop/plugins/viewer/__init__.py": {'conversation', 'transcripts'},
    "agentop/service/v3/common/plugins.py": {'history', 'status.feed', 'transcripts'},
    "agentop/starting.py": {'records', 'tmux'},
}


def _imports(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
            if node.module == "agentop.core":
                found |= {f"agentop.core.{a.name}" for a in node.names if a.name[:1].islower()}
        elif isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
    return found


def test_the_core_uses_nothing_above_it():
    for path in CORE.rglob("*.py"):
        outside = {m for m in _imports(path) if m.startswith("agentop") and not m.startswith("agentop.core")}
        assert outside <= CORE_MAY_USE, f"{path.relative_to(SRC)} imports {sorted(outside - CORE_MAY_USE)}"


def test_only_the_cores_interface_is_used_from_outside_it():
    from agentop.core import _API

    reaching = {}
    for path in SRC.rglob("*.py"):
        if CORE in path.parents:
            continue
        rel = path.relative_to(SRC.parent).as_posix()
        modules = {m.removeprefix("agentop.core.") for m in _imports(path) if m.startswith("agentop.core.")} - _API
        if rel.startswith(("agentop/harnesses/", "agentop/harnesses/")):
            modules -= IMPLEMENTS_HARNESS
        if modules:
            reaching[rel] = modules
    new = {rel: sorted(mods - STILL_REACHING_IN.get(rel, set())) for rel, mods in reaching.items()
           if mods - STILL_REACHING_IN.get(rel, set())}
    assert not new, f"Use agentop.core's interface instead of its modules: {new}"
    gone = {rel: sorted(mods - reaching.get(rel, set())) for rel, mods in STILL_REACHING_IN.items()
            if mods - reaching.get(rel, set())}
    assert not gone, f"No longer imported; take them off STILL_REACHING_IN: {gone}"


def _imports_in_functions(path: Path) -> list[int]:
    lines = []
    for scope in ast.walk(ast.parse(path.read_text())):
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines += [n.lineno for n in ast.walk(scope) if isinstance(n, (ast.Import, ast.ImportFrom))]
    return sorted(set(lines))


def test_the_core_and_the_harnesses_import_only_at_the_top():
    paths = [*CORE.rglob("*.py"), *(SRC / "harnesses").rglob("*.py"), SRC / "ops.py", SRC / "coordinator.py"]
    inside = {path.relative_to(SRC).as_posix(): lines for path in paths if (lines := _imports_in_functions(path))}
    assert not inside, f"Import at the top of the file, not in a function: {inside}"


def test_the_cores_models_are_plain_data_that_import_nothing_of_the_core():
    assert not {m for m in _imports(CORE / "models.py") if m.startswith("agentop.core")}
