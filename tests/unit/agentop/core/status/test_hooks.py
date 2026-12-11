from agentop.core.status import hooks as signals


def test_lifecycle_and_ignored_notifications():
    status = signals.Status()
    def send(event, kind="", tool="claude"):
        status.apply({"at": status.at + 1, "event": event, "kind": kind, "tool": tool})
    send("SessionStart")
    assert status.state == "idle"
    send("UserPromptSubmit")
    send("Notification", "idle_prompt")
    assert status.state == "working"
    send("Notification", "permission_prompt")
    assert status.state == "input"
    send("PostToolUse")
    assert status.state == "working"
    send("StopFailure")
    assert status.state == "done"
    send("PreToolUse", "request_user_input", "codex")
    assert status.state == "input"
    send("Interrupt", tool="codex")
    assert status.state == "done"


def test_interruption_fallback_requires_seen_busy():
    fallback = signals.ScreenFallback()
    status = signals.Status("working", 1, "UserPromptSubmit", "claude", True)
    assert fallback.apply(status, "idle", 2).state == "working"
    assert fallback.apply(status, "esc to interrupt", 3).state == "working"
    assert fallback.apply(status, "idle", 4).state == "working"
    assert fallback.apply(status, "idle", 5).state == "done"


def test_incremental_reader_handles_partial_records_truncation_and_relaunch(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    signals.launch_flags("codex", "agent")
    path = signals.event_path("agent")
    reader = signals.EventReader("agent")
    assert reader.read() is None
    with path.open("ab") as stream:
        stream.write(b'{"event":"UserPromptSubmit","at":1,"tool":"codex"}\n{"event":"St')
    assert reader.read().state == "working"
    saved_offset = reader.offset
    assert reader.read().state == "working"
    assert reader.offset == saved_offset
    with path.open("ab") as stream:
        stream.write(b'op","at":2,"tool":"codex"}\n')
    assert reader.read().state == "done"
    path.write_text('{"event":"UserPromptSubmit","at":3,"tool":"codex"}\n')
    assert reader.read().state == "working"
    signals.launch_flags("codex", "agent")
    assert reader.read() is None
    path.write_text('{"event":"Stop","at":4,"tool":"codex"}\n')
    assert reader.read().state == "done"


def test_codex_permission_requires_visible_approval():
    fallback = signals.ScreenFallback()
    status = signals.Status("working", 1, "PermissionRequest", "codex", True)
    assert fallback.apply(status, "Automatically reviewing permission", 2).state == "working"
    screen = "Would you like to run the following command?\n1. Yes, proceed (y)\n2. No"
    assert fallback.apply(status, screen, 3).state == "input"
    assert fallback.apply(status, screen, 4).at == 3
