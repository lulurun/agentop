from __future__ import annotations

import pytest

from agentop import skills
from agentop.harnesses.base import Harness


class Tool(Harness):
    def __init__(self, name, binary, skills_root=None):
        self.name = name
        self._binary = binary
        self._skills = skills_root

    @property
    def launch_cmd(self):
        return f"{self._binary} --flag"

    def skills_dir(self):
        return self._skills


def program(folder, name):
    path = folder / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)


@pytest.fixture
def bare_path(tmp_path, monkeypatch):
    """A PATH with nothing on it, and a shell whose rc files add a folder to it."""
    service_bin = tmp_path / "service-bin"
    shell_bin = tmp_path / "shell-bin"
    service_bin.mkdir()
    shell_bin.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    # The rc file talks, as real ones do, and only the shell sees shell_bin.
    (home / ".profile").write_text(f'echo "welcome"\nexport PATH="{shell_bin}:$PATH"\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("ENV", str(home / ".profile"))
    monkeypatch.setenv("PATH", f"{service_bin}:/usr/bin:/bin")
    return service_bin, shell_bin


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    source = tmp_path / "bundle"
    for name in ("one", "two"):
        (source / name).mkdir(parents=True)
        (source / name / "SKILL.md").write_text(f"# {name}\n")
    (source / "not-a-skill").mkdir()
    monkeypatch.setattr(skills, "HERE", source)
    return source
