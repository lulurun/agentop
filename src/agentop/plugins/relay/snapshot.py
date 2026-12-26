"""A private copy of what is stored, so a change is found without reading it back.

Containers are copied and immutable values shared, which makes comparing the two cheap.
"""


def copy(value):
    """A copy which no later change in place to `value` can reach."""
    if isinstance(value, dict):
        result = dict(value)
        for key, item in value.items():
            if isinstance(item, (dict, list, tuple)):
                result[key] = copy(item)
        return result
    if isinstance(value, list):
        result = list(value)
        for index, item in enumerate(value):
            if isinstance(item, (dict, list, tuple)):
                result[index] = copy(item)
        return result
    if isinstance(value, tuple):
        return tuple(map(copy, value))
    return value


def same(data, stored):
    """Whether state holds what is stored, in the same order where its records have one."""
    if data != stored or list(data) != list(stored):
        return False
    for key, section in data.items():
        if isinstance(section, dict):
            if list(section) != list(stored[key]):
                return False
            if key == 'usage_v1' and any(isinstance(entries, dict) and list(entries) != list(stored[key][name])
                                         for name, entries in section.items()):
                return False
    return True


def update(stored, data):
    """A new copy of `data`, taking from the copy `stored` the records which still equal it."""
    return {key: _update(stored.get(key), section, 2 if key == 'usage_v1' else 1) for key, section in data.items()}


def _update(old, value, depth):
    if depth and isinstance(value, dict) and isinstance(old, dict):
        return {key: _update(old.get(key), item, depth - 1) for key, item in value.items()}
    if depth and isinstance(value, list) and isinstance(old, list):
        return [_update(old[i] if i < len(old) else None, item, depth - 1) for i, item in enumerate(value)]
    return old if type(old) is type(value) and old == value else copy(value)


class Loaded(dict):
    """State which, read under the project lock, carries `stored`: the file's stamp and a copy of what it holds."""

    stored = None
