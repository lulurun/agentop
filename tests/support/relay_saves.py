"""Check every Relay save in the suite against a full comparison with what is then on disk."""

import json
import os

import pytest

from agentop.core import Projects
from agentop.plugins.relay import engine, journal, relay

# Not json.loads and json.dumps: tests count and replace those.
_decode, _encode = json.JSONDecoder().decode, json.JSONEncoder(sort_keys=True).encode


def _canonical(data):
    """The JSON value, type-exact, with the order of the record maps."""
    data = _decode(json.JSONEncoder().encode(data))
    order = [list(data), *(list(v) for v in data.values() if isinstance(v, dict)),
             *(list(v) for v in data.get('usage_v1', {}).values() if isinstance(v, dict))]
    return _encode(data), order


def _on_disk(path):
    data = _decode(path.read_text())
    if data.get('schema_version') == journal.SCHEMA:
        generation, revision = data['storage_generation'], data['storage_revision']
        with journal._connect(journal._directory(path, generation) / journal.DB, readonly=True) as db:
            visible, arguments = journal._visible(db, generation, revision)
            rows = db.execute(
                f'SELECT section, key, payload FROM records WHERE {visible} ORDER BY (section != \'\'), '
                "(section LIKE 'rounds/%' OR section LIKE 'usage/%'), section, position", arguments).fetchall()
        data = {}
        for section, key, payload in rows:
            value = _decode(payload)
            if not section:
                data[key] = value
            elif section.startswith('rounds/'):
                data['workers'][section.removeprefix('rounds/')]['rounds'].append(value)
            elif section.startswith('usage/'):
                data['usage_v1'][section.removeprefix('usage/')][key] = value
            elif isinstance(data[section], list):
                data[section].append(value)
            else:
                data[section][key] = value
    return data


def check(project, data):
    """Fail unless the stored state is `data`."""
    path = Projects.meta_dir(project) / 'relay.json'
    assert _canonical(data) == _canonical(_on_disk(path)), f'{os.fspath(path)} does not hold what was just saved'


@pytest.fixture(autouse=True)
def verified_saves(request, monkeypatch):
    if request.node.get_closest_marker('unverified_saves'):
        return
    real = relay.save

    def save(project, data):
        real(project, data)
        check(project, data)

    monkeypatch.setattr(relay, 'save', save)
    monkeypatch.setattr(engine, 'save', save)
