import json
import os
import time

import pytest

from agentop.harnesses import get_agent, session_files, transcript_index
from agentop.harnesses.transcript_index import FolderCache
from agentop.plugins.relay import discovery


@pytest.fixture
def clock(monkeypatch):
    """Moves time.time ahead."""
    real, ahead = time.time, [10.0]
    monkeypatch.setattr(time, 'time', lambda: real() + sum(ahead))
    return ahead.append


@pytest.fixture
def scans(monkeypatch):
    found, scan = [], FolderCache._scan
    monkeypatch.setattr(FolderCache, '_scan', staticmethod(lambda path: found.append(path) or scan(path)))
    return found


def names(cache, path):
    return {name for listing in cache.walk(str(path)) for name in listing.files}


def test_a_folder_is_listed_again_only_when_it_changes(tmp_path, clock, scans):
    (tmp_path / 'a').mkdir()
    (tmp_path / 'a' / 'one').touch()
    cache = FolderCache()
    assert names(cache, tmp_path) == {'one'}
    clock(5)
    scans.clear()
    cache.begin()
    names(cache, tmp_path)
    assert not scans
    (tmp_path / 'a' / 'two').touch()
    assert names(cache, tmp_path) == {'one'}, 'a round sees one listing'
    cache.begin()
    assert names(cache, tmp_path) == {'one', 'two'}
    assert scans == [str(tmp_path / 'a')]


def test_a_listing_made_as_its_folder_changed_is_not_trusted(tmp_path, scans):
    cache = FolderCache()
    names(cache, tmp_path)
    cache.begin()
    names(cache, tmp_path)
    assert len(scans) == 2


def test_a_change_the_filesystem_did_not_stamp_is_found_by_the_routine_relisting(tmp_path, clock, monkeypatch):
    for n in range(40):
        (tmp_path / f'{n:02d}').mkdir()
    cache = FolderCache()
    names(cache, tmp_path)
    (tmp_path / '39' / 'hidden').touch()
    listing = cache._listings[f'{tmp_path}/39']
    stat = os.stat(tmp_path / '39')
    listing.stamp = stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns
    cache.begin()
    assert names(cache, tmp_path) == set()
    clock(transcript_index.RELIST_SECONDS)
    for _ in range(41 // transcript_index.RELISTS + 1):
        cache.begin()
        names(cache, tmp_path)
    assert names(cache, tmp_path) == {'hidden'}


def test_folders_no_longer_asked_for_are_forgotten(tmp_path, clock):
    (tmp_path / 'a').mkdir()
    cache = FolderCache()
    names(cache, tmp_path)
    (tmp_path / 'a').rmdir()
    clock(transcript_index.UNUSED_SECONDS)
    cache.begin()
    names(cache, tmp_path)
    clock(transcript_index.UNUSED_SECONDS)
    cache.begin()
    assert len(cache) == 0


def headers(root):
    finder = session_files.TranscriptFinder()
    return finder, discovery.Headers(finder.rollouts(root))


def rollout(path, thread, parent):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': thread, 'parent_thread_id': parent}}) + '\n')


def test_a_header_rewritten_in_place_is_read_again_by_the_routine_check(tmp_path, clock):
    path = tmp_path / 'sessions' / 'rollout-x-a.jsonl'
    rollout(path, 'a', 'parent-one')
    finder, found = headers(tmp_path)
    found.refresh(True)
    assert [t for t, *_ in found.descendants(['parent-one'])] == ['a']
    rollout(path, 'a', 'parent-two')
    finder.begin()
    found.refresh(True)
    assert not [*found.descendants(['parent-two'])]
    clock(transcript_index.RELIST_SECONDS)
    for _ in range(2):
        finder.begin()
        found.refresh(False)
    assert [t for t, *_ in found.descendants(['parent-two'])] == ['a']
    path.unlink()
    finder.begin()
    found.refresh(False)
    assert not [*found.descendants(['parent-two'])]
    assert not found._known


def test_an_unfinished_header_is_given_up_after_a_while_and_not_checked_every_round(tmp_path, clock, monkeypatch):
    path = tmp_path / 'sessions' / 'rollout-x-a.jsonl'
    path.parent.mkdir(parents=True)
    path.write_text('{"type": "sess')
    finder, found = headers(tmp_path)
    found.refresh(True)
    assert found._partial
    clock(discovery.HEADER_WAIT_SECONDS)
    finder.begin()
    found.refresh(True)
    assert not found._partial and found._known


@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_the_finder_agrees_with_the_tools_own_lookup(tmp_path, monkeypatch, tool):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    agent = get_agent(tool)
    root = agent.transcripts_root()
    if str(tmp_path) not in str(root):
        monkeypatch.setattr(agent, 'transcripts_root', lambda: tmp_path / 'home')
        root = tmp_path / 'home'
    archive = tmp_path / 'archive'
    layouts = {
        'codex': ['sessions/2026/01/02/rollout-x-one.jsonl', 'archived_sessions/rollout-x-two.jsonl.zst',
                  'sessions/2026/01/02/rollout-x-both.jsonl', 'archived_sessions/rollout-x-both.jsonl'],
        'claude': ['-a/one.jsonl', '-a/one/subagents/agent-b.jsonl', '-a/one/subagents/deep/agent-c.jsonl',
                   '-a/one/tool-results/r.txt', '-b/two.jsonl'],
    }[tool]
    for base, files in ((root, layouts), (archive / tool, [f.replace('one', 'kept') for f in layouts])):
        for name in files:
            (base / name).parent.mkdir(parents=True, exist_ok=True)
            (base / name).touch()
    monkeypatch.setattr(session_files.transcripts, 'archive_roots', lambda: [archive])
    finder = session_files.TranscriptFinder()
    wanted = ['one', 'two', 'both', 'kept', 'gone', '../one']
    found = finder.find(tool, wanted)
    assert {t: found.get(t, []) for t in wanted} == {t: session_files.transcript_files(tool, t)[1] for t in wanted}
    assert found['kept'] and 'gone' not in found
