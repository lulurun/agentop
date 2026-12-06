"""Shared fields for transcript-backed request observations."""

import hashlib
import json
import re

FIELDS = ('uncached_input_tokens', 'cache_read_input_tokens', 'cache_write_input_tokens',
          'output_tokens', 'total_input_tokens')


def count(value):
    return value if type(value) is int and value >= 0 else None


def model(value):
    return value if isinstance(value, str) and re.fullmatch(r'[\w.:-]{1,128}', value) else None


def sample(identity, at, model_id, *, kind='request', **tokens):
    key = hashlib.sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()
    return {'id': key, 'at': at, 'model': model(model_id), 'kind': kind,
            **{field: tokens.get(field) for field in FIELDS}}
