from __future__ import annotations

import time

import pytest


def test_a_miss_takes_the_searches_just_before_it_from_the_same_place(tmp_path, monkeypatch):
    from agentop.plugins.memory.recall_log import RecallLog

    log = RecallLog(tmp_path / "recall.jsonl")
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    log.search("old words", 0, 0, "cli")
    clock[0] += 3600
    log.search("sushi", 0, 0, "cli")
    log.search("寿司", 2, 0, "cli")
    log.search("sushi", 0, 0, "cli")
    log.search("from the app", 1, 1, "app")
    entry = log.miss("the sushi place Yamada recommended", "nothing", "cli")
    assert entry["tried"] == ["寿司", "sushi"]
    log.miss("a link", "wrong", "app", tried=["link"])
    with tmp_path.joinpath("recall.jsonl").open("a") as f:
        f.write('{"type": "search", "cut sh')  # a line a crash left half written
    assert [m["looked_for"] for m in log.misses()] == ["a link", "the sushi place Yamada recommended"]
    assert log.status() == {"searches": 5, "empty": 3, "misses": 2, "wrong": 1, "last_miss": log.misses()[0]}
    with pytest.raises(ValueError):
        log.miss("x", "maybe", "cli")
