"""The dependency checks fail where they should: each on a small source tree, through the functions the real tests use."""

import pytest

from tests.support.boundaries import (
    RELAY,
    check_core_depends_on_nothing_above,
    check_cycles,
    check_only_the_cores_interface_is_used,
    check_reaches_none,
    check_reads_nothing,
    check_unresolved,
    components,
    fixture_tree,
    graph,
    mutual_pairs,
)
from tests.support.imports import scan


def tree(tmp_path, files):
    return scan(fixture_tree(tmp_path, files))


def relay(tmp_path, **modules):
    return tree(tmp_path, {f"plugins/relay/{name}.py": text for name, text in modules.items()})


CORE = {"paths.py": "", "ops.py": "", "core/records.py": "from ..paths import HOME\n",
        "core/session.py": "from . import records\n"}


def test_a_core_within_its_exceptions_passes(tmp_path):
    check_core_depends_on_nothing_above(tree(tmp_path, CORE), {"agentop.paths"})


@pytest.mark.parametrize(("path", "text"), [
    ("core/new.py", "import agentop.ops\n"),
    ("core/new.py", "import agentop.ops as o\n"),
    ("core/new.py", "from agentop import ops\n"),
    ("core/new.py", "from agentop.ops import start\n"),
    ("core/new.py", "from .. import ops\n"),
    ("core/new.py", "from ..ops import start\n"),
    ("core/status/new.py", "from ... import ops\n"),
    ("core/__init__.py", "from .. import ops\n"),
    ("core/new.py", "def f():\n    from .. import ops\n"),
    ("core/new.py", "class C:\n    from .. import ops\n"),
    ("core/new.py", "try:\n    pass\nexcept ImportError:\n    from .. import ops\n"),
    ("core/new.py", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from .. import ops\n"),
    ("core/new.py", "import importlib\nimportlib.import_module('agentop.ops')\n"),
    ("core/new.py", "from importlib import import_module as load\nload('..ops', __package__)\n"),
    ("core/new.py", "__import__('agentop.ops')\n"),
    ("core/new.py", "__import__('agentop', fromlist=['ops'])\n"),
    ("core/new.py", "import sys\nsys.modules['agentop.ops'].start()\n"),
])
def test_a_new_core_violation_fails(tmp_path, path, text):
    with pytest.raises(AssertionError, match=r"agentop\.ops"):
        check_core_depends_on_nothing_above(tree(tmp_path, {**CORE, path: text}), {"agentop.paths"})


def test_a_stale_core_exception_fails(tmp_path):
    with pytest.raises(AssertionError, match="take them off CORE_MAY_USE.*agentop.procid"):
        check_core_depends_on_nothing_above(tree(tmp_path, CORE), {"agentop.paths", "agentop.procid"})


OUTSIDE = {**CORE, "harnesses/claude.py": "from ..core import records\n", "plugins/a.py": "from ..core import session\n"}
ALLOWED = {"agentop/plugins/a.py": {"session"}}


def test_the_reviewed_users_of_core_modules_pass(tmp_path):
    check_only_the_cores_interface_is_used(tree(tmp_path, OUTSIDE), {"records"}, ALLOWED)


@pytest.mark.parametrize("text", [
    "import agentop.core.records\n", "from agentop.core.records import x\n", "from ..core import records\n",
    "def f():\n    from ..core.records import x\n",
])
def test_a_new_use_of_a_core_module_fails(tmp_path, text):
    with pytest.raises(AssertionError, match="interface.*agentop/plugins/b.py"):
        check_only_the_cores_interface_is_used(tree(tmp_path, {**OUTSIDE, "plugins/b.py": text}), {"records"}, ALLOWED)


@pytest.mark.parametrize(("harness", "allowed", "message"), [
    ({"records"}, {**ALLOWED, "agentop/plugins/gone.py": {"session"}}, "STILL_REACHING_IN.*gone.py"),
    ({"records", "tmux"}, ALLOWED, "IMPLEMENTS_HARNESS.*tmux"),
])
def test_a_stale_exception_of_the_interface_fails(tmp_path, harness, allowed, message):
    with pytest.raises(AssertionError, match=message):
        check_only_the_cores_interface_is_used(tree(tmp_path, OUTSIDE), harness, allowed)


def test_an_entry_standing_for_a_submodule_allows_only_that_one(tmp_path):
    files = {**CORE, "core/status/hooks.py": "", "core/status/feed.py": "",
             "plugins/a.py": "from ..core.status import hooks\n"}
    entry, stands_for = {"agentop/plugins/a.py": {"status"}}, {("agentop/plugins/a.py", "status"): {"status.hooks"}}
    check_only_the_cores_interface_is_used(tree(tmp_path / "one", files), set(), entry, stands_for)
    more = {**files, "plugins/a.py": "from ..core.status import feed, hooks\n"}
    with pytest.raises(AssertionError, match="status.feed"):
        check_only_the_cores_interface_is_used(tree(tmp_path / "two", more), set(), entry, stands_for)
    with pytest.raises(AssertionError, match="take them off the list beside it"):
        check_only_the_cores_interface_is_used(tree(tmp_path / "three", files), set(), {}, stands_for)


def test_an_acyclic_graph_passes(tmp_path):
    s = relay(tmp_path, a="from . import b, c\n", b="from .c import x\n", c="import json\n")
    check_cycles(s, RELAY, {})
    check_unresolved(s, (RELAY,), [])


@pytest.mark.parametrize("modules", [
    {"a": "from . import b\n", "b": "from . import a\n"},
    {"a": "from . import b\n", "b": "from . import c\n", "c": "from . import a\n"},
    {"a": "from . import b\n", "b": "from . import c\n", "c": "from . import d\n", "d": "from . import a\n"},
    {"a": "from . import b\n", "b": "def f():\n    from . import a\n"},
    {"a": "from .b import x\n", "b": "from .a import y\n"},
    {"a": "import agentop.plugins.relay.b\n", "b": "import agentop.plugins.relay.a as other\n"},
    {"a": "from agentop.plugins.relay import b\n", "b": "from agentop.plugins.relay.a import y\n"},
    {"a": "from ..relay import b\n", "b": "from ...plugins.relay.a import y\n"},
    {"a": "from . import b\n", "b": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import a\n"},
    {"a": "from . import b\n", "b": "import importlib\nimportlib.import_module('.a', __package__)\n"},
    {"a": "from . import b\n", "b": "import importlib as il\nil.import_module('agentop.plugins.relay.a')\n"},
    {"a": "from . import b\n", "b": "__import__('a', globals(), None, [], 1)\n"},
    {"a": "from . import b\n", "b": "GUARD = 'agentop.plugins.relay.a:guard'\n"},
    {"a": "from . import b\n", "b": "from . import shared\n", "__init__": "from . import a\nshared = 1\n"},
    {"a": "from . import b\n", "b": "from .sub import leaf\n", "sub/leaf": "", "sub/__init__": "from .. import a\n"},
])
def test_a_cycle_of_any_length_fails(tmp_path, modules):
    with pytest.raises(AssertionError, match=r"inside an import cycle.* -> "):
        check_cycles(relay(tmp_path, **modules), RELAY, {})


RING = {"a": "from . import b\n", "b": "from . import c\n", "c": "from . import a\n"}
RING_BASELINE = {"a": {"b"}, "b": {"c"}, "c": {"a"}}


def test_a_baseline_cycle_passes(tmp_path):
    check_cycles(relay(tmp_path, **RING), RELAY, RING_BASELINE)


def test_a_new_edge_inside_an_existing_cycle_fails_though_the_component_is_the_same(tmp_path):
    s = relay(tmp_path, **{**RING, "b": "from . import a, c\n"})
    assert components(graph(s, RELAY)) == [["a", "b", "c"]]
    assert mutual_pairs(graph(s, RELAY)) == [("a", "b")]
    with pytest.raises(AssertionError, match=r"remove them.*\['b -> a'\]"):
        check_cycles(s, RELAY, RING_BASELINE)


def test_a_function_local_import_which_closes_a_cycle_fails(tmp_path):
    open_chain = {**RING, "c": ""}
    check_cycles(relay(tmp_path / "before", **open_chain), RELAY, {})
    with pytest.raises(AssertionError, match="c -> a"):
        check_cycles(relay(tmp_path / "after", **{**RING, "c": "def f():\n    from .a import x\n"}), RELAY, {})


def test_a_baseline_entry_no_longer_cyclic_fails_even_while_the_import_stays(tmp_path):
    with pytest.raises(AssertionError, match=r"only shrinks: \['a -> b', 'b -> c', 'c -> a'\]"):
        check_cycles(relay(tmp_path, **{**RING, "c": ""}), RELAY, RING_BASELINE)


@pytest.mark.parametrize("text", [
    "import importlib\nimportlib.import_module(name)\n",
    "import importlib\nimportlib.import_module(f'{__package__}.a')\n",
    "import importlib\nimportlib.import_module('.a', package)\n",
    "from importlib import import_module\nload = import_module\n",
    "import importlib\ngetattr(importlib, 'import_module')('x')\n",
    "__import__(name)\n",
    "__import__('a', fromlist=names)\n",
    "import sys\nsys.modules[name]\n",
    "from sys import modules\nfor name in modules:\n    pass\n",
    "exec(code)\n",
    "import runpy\nrunpy.run_path(path)\n",
])
def test_a_load_the_scan_cannot_follow_fails_until_reviewed(tmp_path, text):
    s = relay(tmp_path, a=text)
    with pytest.raises(AssertionError, match="can't tell what these load"):
        check_unresolved(s, (RELAY,), [])
    reviewed = [(u.source, u.code) for u in s.unresolved]
    check_unresolved(s, (RELAY,), reviewed)


def test_a_review_covers_one_load_and_goes_stale_with_it(tmp_path):
    once = "import importlib\nimportlib.import_module(name)\n"
    reviewed = [(f"{RELAY}.a", "importlib.import_module(name)")]
    with pytest.raises(AssertionError, match="can't tell"):
        check_unresolved(relay(tmp_path / "twice", a=once + "importlib.import_module(name)\n"), (RELAY,), reviewed)
    with pytest.raises(AssertionError, match="take them off"):
        check_unresolved(relay(tmp_path / "none", a=""), (RELAY,), reviewed)


def test_a_module_loading_itself_is_no_cycle(tmp_path):
    s = relay(tmp_path, a="import sys\nsys.modules[__name__]\nHERE = 'agentop.plugins.relay.a:main'\n")
    check_cycles(s, RELAY, {})
    check_unresolved(s, (RELAY,), [])


POLICY = {f"{RELAY}.policy": {"dataclasses", f"{RELAY}.words"}, f"{RELAY}.words": {"time"}}
DECIDES = {"policy": "from dataclasses import dataclass\nfrom .words import clock\n",
           "words": "import time\ndef clock(at):\n    return time.strftime('%H', time.localtime(at))\n", "engine": ""}


def test_a_module_which_only_decides_passes(tmp_path):
    check_reads_nothing(relay(tmp_path, **DECIDES), f"{RELAY}.policy", POLICY)


@pytest.mark.parametrize(("name", "text"), [
    ("policy", "import os\n"),
    ("policy", "import time\n"),
    ("policy", "import subprocess as s\n"),
    ("policy", "from . import engine\n"),
    ("policy", "from agentop.core import Sessions\n"),
    ("policy", "def f():\n    from pathlib import Path\n"),
    ("policy", "def f(name):\n    return open(name)\n"),
    ("policy", "import importlib\nimportlib.import_module('os')\n"),
    ("words", "import os\n"),
    ("words", "from . import engine\n"),
    ("words", "NOW = time.time()\n"),
])
def test_a_module_which_only_decides_may_reach_nothing_else(tmp_path, name, text):
    with pytest.raises(AssertionError):
        check_reads_nothing(relay(tmp_path, **{**DECIDES, name: DECIDES[name] + text}), f"{RELAY}.policy", POLICY)


def test_a_module_no_longer_reached_goes_off_the_list(tmp_path):
    with pytest.raises(AssertionError, match="No longer reached"):
        check_reads_nothing(relay(tmp_path, **{**DECIDES, "policy": "from dataclasses import dataclass\n"}), f"{RELAY}.policy", POLICY)


def test_a_layer_which_reaches_none_of_another_passes(tmp_path):
    s = relay(tmp_path, rule="from . import words\n", words="", store="from . import words\n", engine="from . import rule, store\n")
    check_reaches_none(s, RELAY, {"rule", "words"}, {"store", "engine"})


@pytest.mark.parametrize(("words", "path"), [
    ("from . import store\n", "rule -> words -> store"),
    ("def f():\n    from .far import x\n", "rule -> words -> far -> store"),
    ("GUARD = 'agentop.plugins.relay.store:guard'\n", "rule -> words -> store"),
])
def test_a_layer_which_reaches_another_through_any_module_fails(tmp_path, words, path):
    s = relay(tmp_path, rule="from . import words\n", words=words, far="from . import store\nx = 1\n", store="")
    with pytest.raises(AssertionError, match=path):
        check_reaches_none(s, RELAY, {"rule"}, {"store"})


def test_a_layer_naming_a_module_which_is_gone_fails(tmp_path):
    with pytest.raises(AssertionError, match="No such modules.*gone"):
        check_reaches_none(relay(tmp_path, rule=""), RELAY, {"rule"}, {"gone"})
