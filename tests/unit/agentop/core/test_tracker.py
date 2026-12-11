from agentop.core.tracker import agent_fields, merge_sessions


def test_the_agent_session_id_is_recorded_for_managed_sessions_only():
    rows = {
        "m-1": {"managed": True, "session_id": "S1", "ai_title": "Fix auth", "tool": "fakeagent"},
        "same-2": {"managed": True, "session_id": "S2"},
        "ext": {"managed": False, "session_id": "S3"},
    }
    records = {"m-1": {"tool": "fakeagent"}, "same-2": {"agent_session_id": "S2"}, "ext": {}}
    assert agent_fields(rows, records) == {"m-1": {"agent_session_id": "S1", "ai_title": "Fix auth"}}


def test_a_running_session_records_its_directory_and_process_for_later():
    import os

    import psutil

    rows = {"old-1": {"managed": True, "tool": "antigravity", "cwd": "/w", "pid": os.getpid()}}
    records = {"old-1": {"managed": True}}
    fields = agent_fields(rows, records)["old-1"]
    assert fields == {
        "tool": "antigravity",
        "work_dir": "/w",
        "agent_pid": os.getpid(),
        "agent_started": psutil.Process(os.getpid()).create_time(),
    }
    records["old-1"].update(fields)
    assert agent_fields(rows, records) == {}


NOW = 1000.0


def scan_row(name, tmux=None, **kw):
    return {"name": name, "tool": "claude", "pid": 1, "cwd": "/w", "managed": True, "tmux": tmux, **kw}


def test_running_row_from_scan_and_tmux():
    rows = merge_sessions(
        [scan_row("a-1", {"session": "a-1"}, runtime_seconds=10)],
        {"a-1": 2},
        {"a-1": {"managed": True, "display_name": "a", "created_at": 5.0}},
        {"a-1": {"ai_title": "Title"}},
        NOW,
    )
    row = rows["a-1"]
    assert row["status"] == "running" and row["attachable"] and row["managed"]
    assert row["display_name"] == "a" and row["ai_title"] == "Title"
    assert row["tmux"] == {"session": "a-1", "clients": 2} and row["created_at"] == 5.0


def test_tmux_alive_without_process_is_exited():
    rows = merge_sessions([], {"a-1": 0}, {"a-1": {"managed": True, "status": "running"}}, {}, NOW)
    assert rows["a-1"]["status"] == "exited" and rows["a-1"]["attachable"]


def test_human_input_policy_is_metadata_without_blocking_agent_delivery():
    record = {"managed": True, "human_input": "guarded", "human_input_notice": "Talk to Paxton"}
    row = merge_sessions([scan_row("fox", {"session": "fox"})], {"fox": 0}, {"fox": record}, {}, NOW)["fox"]
    assert row["human_input"] == "guarded" and row["human_input_notice"] == "Talk to Paxton"
    assert not row["readonly"]


def test_tmux_gone_without_process_is_removed():
    assert merge_sessions([], {}, {"a-1": {"managed": True, "status": "running"}}, {}, NOW) == {}


def test_a_stranger_tmux_session_is_not_listed():
    assert merge_sessions([], {"mine": 0}, {}, {}, NOW) == {}


def test_failed_stays_with_or_without_tmux():
    record = {"status": "failed", "error": "boom"}
    with_tmux = merge_sessions([], {"a-1": 0}, {"a-1": record}, {}, NOW)["a-1"]
    without = merge_sessions([], {}, {"a-1": record}, {}, NOW)["a-1"]
    assert with_tmux["status"] == "failed" and with_tmux["attachable"] and with_tmux["error"] == "boom"
    assert without["status"] == "failed" and not without["attachable"]


def test_external_process_outside_tmux_is_not_attachable():
    row = merge_sessions([scan_row("claude-9", managed=False)], {}, {}, {}, NOW)["claude-9"]
    assert row["status"] == "running" and not row["attachable"] and not row["managed"]


def test_external_tmux_session_can_differ_from_the_id():
    row = merge_sessions([scan_row("claude-9", {"session": "work"}, managed=False)], {"work": 1}, {}, {}, NOW)
    assert row["claude-9"]["tmux"] == {"session": "work", "clients": 1}
