import multiprocessing
import os

from agentop.core import records as registry


def _writer(home, prefix):
    os.environ["AGENTOP_HOME"] = home
    for i in range(25):
        registry.upsert_session(f"{prefix}-{i}", {"managed": True})


def test_concurrent_processes_do_not_lose_writes(tmp_path):
    procs = [multiprocessing.Process(target=_writer, args=(str(tmp_path), p)) for p in "abcd"]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
    os.environ["AGENTOP_HOME"] = str(tmp_path)
    try:
        assert len(registry.load()["sessions"]) == 100
    finally:
        del os.environ["AGENTOP_HOME"]
