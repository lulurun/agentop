from __future__ import annotations

import os
import sqlite3

import psutil

from agentop.harnesses.codex import CodexHarness
from testsupport.codex import THREAD_A, log, title
from testsupport.codex import home as home


def test_no_record_means_no_title(home):
    assert title(CodexHarness()) is None


def test_log_lines_from_an_earlier_process_with_the_same_pid_are_ignored(home):
    started = psutil.Process(os.getpid()).create_time()
    log(home, os.getpid(), THREAD_A, ts=started - 3600)
    assert title(CodexHarness()) is None


def test_another_pid_with_the_same_prefix_is_not_mixed_up(home):
    log(home, int(f"{os.getpid()}1"), THREAD_A)
    assert title(CodexHarness()) is None


def test_a_thread_is_remembered_after_codex_trims_its_log(home):
    agent = CodexHarness()
    log(home, os.getpid(), THREAD_A)
    assert title(agent) == "Resumed talk"
    with sqlite3.connect(home / "logs_2.sqlite") as db:
        db.execute("DELETE FROM logs")
    assert title(agent) == "Resumed talk"


def test_resume_on_the_command_line_names_the_thread(home, monkeypatch):
    agent = CodexHarness()
    monkeypatch.setattr(psutil.Process, "cmdline", lambda self: ["codex", "resume", THREAD_A])
    assert title(agent) == "Resumed talk"
