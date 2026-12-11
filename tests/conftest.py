from tests.support.checkout import use_checkout_src
from tests.support.fixtures import (
    fake_agents,
    harnesses_follow_agents,
    listed,
    no_real_model,
    private_agentop_home,
    private_harness_catalogue,
    tmux_server,
)

__all__ = [
    "fake_agents",
    "harnesses_follow_agents",
    "listed",
    "no_real_model",
    "private_agentop_home",
    "private_harness_catalogue",
    "tmux_server",
]


def pytest_configure(config):
    use_checkout_src(config)
