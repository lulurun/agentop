import json
from datetime import UTC, datetime

from agentop.agentclis import session_files
from agentop.agentclis import get_agent


def stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat()


def codex_count(at, total, last):
    return {'type': 'event_msg', 'timestamp': stamp(at), 'payload': {
        'type': 'token_count', 'info': {'total_token_usage': total, 'last_token_usage': last}}}


def claude_message(at, key, usage, **fields):
    return {'type': 'assistant', 'timestamp': stamp(at), **fields, 'message': {
        'id': key, 'model': 'claude-test', 'usage': usage, 'content': 'fixture private text'}}


def write(path, records):
    path.write_text(''.join(json.dumps(record) + '\n' for record in records))


def test_codex_cumulative_requests_dedup_reset_and_missing_fields(tmp_path):
    path = tmp_path / 'codex.jsonl'

    def counts(i, r, w, o):
        return {'input_tokens': i, 'cached_input_tokens': r, 'cache_write_input_tokens': w, 'output_tokens': o}

    first = codex_count(1, counts(100, 20, 10, 5), counts(100, 20, 10, 5))
    second = codex_count(2, counts(240, 70, 20, 15), counts(140, 50, 10, 10))
    write(path, [{'type': 'turn_context', 'payload': {'model': 'gpt-test'}}, first, second, first,
                 codex_count(3, counts(240, 70, 20, 15), counts(140, 50, 10, 10)),
                 codex_count(4, counts(15, 2, 1, 2), counts(15, 2, 1, 2)),
                 codex_count(5, counts(45, 12, 3, 6), counts(30, 10, 2, 4)),
                 codex_count(6, {'input_tokens': 52, 'output_tokens': 9}, None)])
    one, two, reset, after, cumulative = get_agent('codex').request_usage(path)
    assert (one['total_input_tokens'], one['uncached_input_tokens'], one['output_tokens']) == (100, 70, 5)
    assert (two['uncached_input_tokens'], two['cache_read_input_tokens'], two['cache_write_input_tokens']) == (80, 50, 10)
    assert reset['kind'] == 'unavailable' and reset['total_input_tokens'] is None
    assert (after['kind'], after['total_input_tokens'], after['output_tokens']) == ('request', 30, 4)
    assert (cumulative['kind'], cumulative['total_input_tokens'], cumulative['output_tokens']) == ('cumulative_interval', 7, 3)
    assert cumulative['interval_started_at'] == 5
    assert cumulative['uncached_input_tokens'] is None and cumulative['cache_write_input_tokens'] is None


def test_codex_inherited_and_mismatching_counts_do_not_become_requests(tmp_path):
    path = tmp_path / 'codex.jsonl'
    write(path, [
        codex_count(1, {'input_tokens': 1000}, {'input_tokens': 100}),
        codex_count(2, {'input_tokens': 1200}, {'input_tokens': 100}),
        codex_count(3, {'input_tokens': 1250}, {'input_tokens': 50}),
    ])
    first, second, third = get_agent('codex').request_usage(path)
    assert [row['kind'] for row in (first, second, third)] == ['unavailable', 'unavailable', 'request']
    assert third['total_input_tokens'] == 50
    assert third['uncached_input_tokens'] is None


def test_claude_request_ids_and_additive_cache_fields(tmp_path):
    path = tmp_path / 'claude.jsonl'
    counts = {'input_tokens': 2, 'cache_read_input_tokens': 50, 'cache_creation_input_tokens': 18, 'output_tokens': 5}
    write(path, [claude_message(10, 'msg-a', counts),
                 claude_message(11, 'side', counts, isSidechain=True),
                 claude_message(12, 'msg-a', {**counts, 'output_tokens': 9}),
                 claude_message(13, 'msg-b', {'input_tokens': 7, 'output_tokens': 0}),
                 claude_message(14, 'missing-usage', {})])
    one, two, missing = get_agent('claude').request_usage(path)
    assert (one['at'], one['total_input_tokens'], one['uncached_input_tokens'], one['output_tokens']) == (10, 70, 2, 9)
    assert two['uncached_input_tokens'] == 7 and two['output_tokens'] == 0
    assert two['total_input_tokens'] is None and two['cache_read_input_tokens'] is None
    assert missing['kind'] == 'unavailable' and missing['total_input_tokens'] is None
    assert 'fixture private text' not in json.dumps([one, two])
    assert session_files.request_usage('antigravity', 'unsupported-conversation') == ('unsupported_tool', [])
