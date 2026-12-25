from tests.support.checkout import use_checkout_src
from tests.support.children import child
from tests.support.fixtures import (
    fake_agents,
    harnesses_follow_agents,
    listed,
    no_real_model,
    no_real_remote,
    private_agentop_home,
    private_harness_catalogue,
    private_transcript_archives,
    tmux_server,
)
from tests.support.relay_saves import private_reuse, verified_saves

__all__ = [
    "child",
    "fake_agents",
    "harnesses_follow_agents",
    "listed",
    "no_real_model",
    "private_agentop_home",
    "private_harness_catalogue",
    "private_reuse",
    "private_transcript_archives",
    "tmux_server",
    "verified_saves",
]


def pytest_configure(config):
    use_checkout_src(config)
    config.addinivalue_line("markers", "unverified_saves: skip the check of each Relay save against disk")
