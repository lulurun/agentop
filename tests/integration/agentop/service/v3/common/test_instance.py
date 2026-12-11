from agentop.service.v3.common.instance import Config, Identity


def test_started_commit_stays_when_the_checkout_moves(monkeypatch):
    from agentop.service.v3.common.instance import Instance

    instance = Instance(Config(), Identity("t", "i", "box"))
    monkeypatch.setattr(Instance, "checkout_commit", classmethod(lambda cls: "aaaaaaa"))
    assert instance.started_commit() == "aaaaaaa"
    monkeypatch.setattr(Instance, "checkout_commit", classmethod(lambda cls: "bbbbbbb"))
    assert instance.started_commit() == "aaaaaaa"
