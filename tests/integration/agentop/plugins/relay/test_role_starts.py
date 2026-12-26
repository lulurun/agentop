"""Paxton and Fox start under the state lock, so their start keeps a 30 s budget; a certain failure is retried later."""

import pytest

from agentop import harnesses
from agentop.core import Projects, StartFailed
from agentop.core import launch as launcher
from agentop.plugins.relay import errors, relay, store
from tests.integration.agentop.plugins.relay.test_launch_failures import execute
from tests.support.relay import local, pilot

__all__ = ['local']


def budgets(monkeypatch, tool):
    """The total start budget each launch of `tool` runs within, in order."""
    seen = []
    agent = harnesses.get_agent(tool)
    for method in ('start_session', 'resume_session'):
        real = getattr(agent, method)

        def wrapped(*args, _real=real, **kwargs):
            seen.append(launcher._WITHIN.get())
            return _real(*args, **kwargs)

        monkeypatch.setattr(agent, method, wrapped)
    return seen


def restart_fox(local, p):
    local.live.pop(p.fox)
    with store.locked('pilot'):
        data = store.load('pilot')
        return relay.ensure_role(Projects.get('pilot'), data, 'fox')


def test_a_role_start_runs_within_thirty_seconds_and_a_worker_start_does_not(local, monkeypatch):
    p = pilot(local)
    fox_starts = budgets(monkeypatch, 'claude')
    worker_starts = budgets(monkeypatch, 'codex')
    restart_fox(local, p)
    execute(local, p)
    from agentop.plugins.relay import delivery
    delivery.tick('pilot')
    assert fox_starts == [relay.ROLE_START_SECONDS] and worker_starts == [None]


def test_a_role_whose_start_failed_for_certain_is_started_again_after_a_while(local, monkeypatch):
    p = pilot(local)
    agent = harnesses.get_agent('claude')
    real = agent.resume_session
    failing = [True]

    budgets_seen = []

    def resume(*args, name, **kwargs):
        budgets_seen.append(launcher._WITHIN.get())
        if failing[0]:
            failing[0] = False
            local.live[name] = 0
            raise StartFailed('The shell was not ready within 30s', name, reason='shell_not_ready', why='withdrawn',
                              evidence={'remedies': ['remove ~/.pyenv/shims/.pyenv-shim']})
        return real(*args, name=name, **kwargs)

    monkeypatch.setattr(agent, 'resume_session', resume)
    killed = []
    monkeypatch.setattr(relay.Session, 'kill', lambda name: killed.append(name) or local.live.pop(name, None))
    with pytest.raises(StartFailed):
        restart_fox(local, p)
    failed = store.load('pilot')['roles']['fox']
    assert failed['startup_failure']['reason'] == 'shell_not_ready' and failed['startup_failure']['confirmed']
    with store.locked('pilot'), pytest.raises(errors.Conflict) as refused:
        relay.ensure_role(Projects.get('pilot'), store.load('pilot'), 'fox')
    assert 'did not start' in str(refused.value) and 'shell_not_ready' in str(refused.value)
    assert 'pyenv-shim' in str(refused.value) and 'uncertain' not in str(refused.value)
    now = relay.time.time()
    monkeypatch.setattr(relay.time, 'time', lambda: now + relay.ROLE_RETRY_SECONDS + 1)
    with store.locked('pilot'):
        entry = relay.ensure_role(Projects.get('pilot'), store.load('pilot'), 'fox')
    assert killed == [failed['session']] and entry['ready'] and entry['session'] != failed['session']
    # The retry, after closing the kept session, starts within the same budget as the first try.
    assert budgets_seen == [relay.ROLE_START_SECONDS, relay.ROLE_START_SECONDS]


def test_an_uncertain_role_start_still_waits_for_the_owner(local, monkeypatch):
    p = pilot(local)
    agent = harnesses.get_agent('claude')

    def resume(*args, name, **kwargs):
        local.live[name] = 0
        raise StartFailed('claude did not start within 30s', name, reason='agent_not_seen', confirmed=False,
                          why='The shell took the launch')

    monkeypatch.setattr(agent, 'resume_session', resume)
    with pytest.raises(StartFailed):
        restart_fox(local, p)
    now = relay.time.time()
    monkeypatch.setattr(relay.time, 'time', lambda: now + relay.ROLE_RETRY_SECONDS + 1)
    with store.locked('pilot'), pytest.raises(errors.Conflict) as refused:
        relay.ensure_role(Projects.get('pilot'), store.load('pilot'), 'fox')
    assert 'uncertain' in str(refused.value)
