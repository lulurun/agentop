"""Only worker_launch.py writes a Worker's launch fields, and the check behind that fails for each way to write one."""

from pathlib import Path

import pytest

from agentop.plugins.relay import worker_launch
from tests.support.launch_writes import check_writes

FIELDS = worker_launch.FIELDS
# The same keys of other records: messages, roles, scripts and the launch defaults of a plan and an action.
OTHER_RECORDS = {
    ("delivery", "dispatch", "m", "error"): 1,
    ("delivery", "reconcile_records", "m", "error"): 1,
    ("delivery", "reconcile_records", "entry", "stopped"): 2,
    ("engine", "normalize", "action", "launch"): 1,
    ("engine", "normalize", "normalized", "launch"): 1,
    ("scripts", "run", "result", "error"): 1,
}


def test_no_other_module_writes_a_workers_launch_fields():
    check_writes(Path(worker_launch.__file__).parent, "worker_launch", FIELDS, OTHER_RECORDS)


def check(tmp_path, body, reviewed=None):
    (tmp_path / "worker_launch.py").write_text("def move(w):\n    w['launch'] = 'queued'\n")
    (tmp_path / "other.py").write_text("def f(w, x, action):\n" + "".join(f"    {line}\n" for line in body.splitlines()))
    check_writes(tmp_path, "worker_launch", FIELDS, reviewed or {})


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("form", [
    "w['{0}'] = x",
    "w.update({0}=x)",
    "w.update({{'{0}': x}})",
    "w.setdefault('{0}', x)",
    "w.pop('{0}', None)",
    "del w['{0}']",
])
def test_each_form_fails_for_each_field(tmp_path, field, form):
    with pytest.raises(AssertionError, match=rf"Only worker_launch.*'f', 'w', '{field}', 1"):
        check(tmp_path, form.format(field))


@pytest.mark.parametrize("code", [
    "data['workers'][x]['launch'] = 'queued'",
    "w['launch'] += x",
    "w['id'], w['launch'] = x",
    "w |= {'launch': x}",
    "w.update(status=x, launch=x)",
    "w.update(dict(launch=x))",
    "w.update(**{'launch': x})",
    "w.update({**x, **{'launch': x}})",
    "w.update({'launch': x} if x else {})",
    "w.update([('launch', x)])",
    "dict.update(w, launch=x)",
    "dict.pop(w, 'launch')",
    "w.__setitem__('launch', x)",
    "operator.setitem(w, 'launch', x)",
    "for key in ('id', 'launch'):\n    w.pop(key, None)",
    "key = 'launch'\nw[key] = x",
    "w['launch_identity']['pid'] = x",
    "del w['launch_claim']['token']",
    "w.setdefault('launch_attempts', []).append(x)",
    "(w.get('replacement') or {}).update(state=x)",
    "held = w.get('writer_hold')\nheld['told'] = True",
    "if held := w.get('writer_hold'):\n    held.update(told=True)",
    "data['workers'][x] = {'id': x, 'rounds': [], 'launch': 'queued'}",
])
def test_less_plain_forms_fail(tmp_path, code):
    with pytest.raises(AssertionError, match=r"Only worker_launch"):
        check(tmp_path, code)


@pytest.mark.parametrize("code", [
    "return w['launch'], w.get('launch', 'started'), 'launch' in w",
    "return {'worker': w['id'], 'launch': w.get('launch')}",
    "worker_launch.stop(w, 'budget')",
    "w.update(status='failed', note='launch')",
    "event(w, 'worker.launch-failed', launch=x, error=x)",
    "launch = action.get('launch', {})\nreturn {**launch, 'base': x}",
    "failure = w.get('launch_failure') or {}\nreturn failure.get('reason')",
    "for key in ('id', 'note'):\n    w.pop(key, None)",
])
def test_reads_and_other_fields_pass(tmp_path, code):
    check(tmp_path, code)


def test_plan_configuration_passes_where_it_was_reviewed_and_nowhere_else(tmp_path):
    reviewed = {("other", "f", "action", "launch"): 1}
    check(tmp_path, "action['launch'] = launch_config(x)", reviewed)
    with pytest.raises(AssertionError, match=r"'w', 'launch', 1"):
        check(tmp_path, "action['launch'] = launch_config(x)\nw['launch'] = x", reviewed)
    with pytest.raises(AssertionError, match=r"'action', 'launch', 2"):
        check(tmp_path, "action['launch'] = launch_config(x)\naction['launch'] = x", reviewed)


def test_a_reviewed_write_which_has_gone_fails(tmp_path):
    with pytest.raises(AssertionError, match="take them off the reviewed list"):
        check(tmp_path, "return x", {("other", "f", "action", "launch"): 1})
