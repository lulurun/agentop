from types import SimpleNamespace

import pytest

from agentop.service.v3.common.instance import Config, Identity
from tests.support.start import cwd

__all__ = ["cwd"]


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["--host", "10.0.0.5"], "http://10.0.0.5:9775#token=secret"),
        (["--url", "http://203.0.113.9:7700/agentop/"], "http://203.0.113.9:7700/agentop#token=secret"),
    ],
)
def test_connect_info_can_name_a_proxy_path(argv, expected, monkeypatch, capsys):
    from types import SimpleNamespace

    from agentop import cli

    monkeypatch.setattr(Config, "load", staticmethod(lambda: SimpleNamespace(tls=False, host="127.0.0.1", port=9775)))
    monkeypatch.setattr(Identity, "load_or_create", staticmethod(lambda: SimpleNamespace(token="secret")))
    args = SimpleNamespace(host=None, url=None)
    setattr(args, argv[0].removeprefix("--"), argv[1])
    cli.cmd_service_connect_info(args)
    assert capsys.readouterr().out.strip() == expected


def test_service_status_shows_the_ref_and_commit_not_the_package_version(monkeypatch, capsys):
    from types import SimpleNamespace

    from agentop import cli

    info = {"name": "host", "version": "2.5.0", "ref": "main", "commit": "a6cf512", "manager": "systemd"}
    monkeypatch.setattr(cli, "_service_api", lambda *a, **k: (200, info))
    cli.cmd_service_status(SimpleNamespace())
    assert "version main (a6cf512)" in capsys.readouterr().out


def test_cli_can_disable_claude_remote_control(monkeypatch, capsys, cwd):
    from agentop import cli

    seen = {}

    class FakeOps:
        def current_session(self):
            return None

        def get_sessions(self, with_meta=False):
            return []

        def start_session(self, project, tool, name, *, work_dir, model, prompt, remote_control):
            seen.update(tool=tool, cwd=work_dir, name=name, remote_control=remote_control, project=project)
            return {"id": "dev-abc123", "pid": 123, "tool": tool, "model": None, "work_dir": work_dir, "tmux": "dev-abc123"}

    monkeypatch.setattr(cli, "_ops", lambda: FakeOps())
    args = SimpleNamespace(
        tool="claude",
        cwd=cwd,
        session_name="dev",
        project="alpha",
        prompt=None,
        model=None,
        untracked=False,
        no_remote_control=True,
        json=False,
    )

    cli.cmd_start(args)

    assert seen["remote_control"] is False
    assert seen["project"] == "alpha"
    assert "Started:  dev-abc123" in capsys.readouterr().out


def test_service_diagnostics_prints_only_the_json_and_tells_an_older_service(monkeypatch, capsys):
    import json

    from agentop import cli

    asked = []
    answers = [(200, {"format": 1, "slow": []}), (404, {"detail": "Not Found"}), None]
    monkeypatch.setattr(cli, "_service_api", lambda config, *asked_for: asked.append(asked_for) or answers.pop(0))
    cli.cmd_service_diagnostics(SimpleNamespace())
    assert json.loads(capsys.readouterr().out) == {"format": 1, "slow": []} and asked == [("GET", "/conn/diagnostics")]
    for said in ("older", "nothing is answering"):
        with pytest.raises(SystemExit) as end:
            cli.cmd_service_diagnostics(SimpleNamespace())
        out, err = capsys.readouterr()
        assert end.value.code == 1 and not out and said in err
