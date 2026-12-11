from __future__ import annotations

from agentop.harnesses import catalogue
from testsupport.host import Tool, program
from testsupport.host import bare_path as bare_path


def test_locate_finds_programs_on_the_service_path_and_the_shell_path(bare_path):
    service_bin, shell_bin = bare_path
    program(service_bin, "alpha")
    program(shell_bin, "beta")
    tools = [Tool("a", "alpha"), Tool("b", "beta"), Tool("c", "gamma")]
    assert catalogue.locate(tools) == {"a": str(service_bin / "alpha"), "b": str(shell_bin / "beta")}


def test_locate_survives_a_missing_shell(bare_path, monkeypatch):
    service_bin, _ = bare_path
    program(service_bin, "alpha")
    monkeypatch.setenv("SHELL", "/nonexistent/shell")
    assert list(catalogue.locate([Tool("a", "alpha"), Tool("b", "beta")])) == ["a"]
