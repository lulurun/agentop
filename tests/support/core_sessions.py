import pytest

from agentop.core import (
    Sessions,
)
from agentop.core.status import feed


@pytest.fixture
def local_feed():
    status_feed = feed.StatusFeed()
    Sessions.use_feed(status_feed)
    yield status_feed
    Sessions.use_feed(None)


def started(tmp_path, name="core-dev", **fields):
    return Sessions.start("fakeagent", str(tmp_path), name=name, display_name="dev", **fields)
