from __future__ import annotations

import pytest

from agentop import harnesses
from agentop.harnesses import catalogue
from testsupport.host import Tool, program
from testsupport.host import bare_path as bare_path
from testsupport.host import bundle as bundle


def test_prepare_installs_skills_only_for_installed_tools(bundle, bare_path, tmp_path, monkeypatch):
    service_bin, _ = bare_path
    program(service_bin, "alpha")
    with_skills = tmp_path / "alpha-skills"
    missing_skills = tmp_path / "beta-skills"
    monkeypatch.setattr(harnesses, "AGENTS", [Tool("a", "alpha", with_skills), Tool("b", "beta", missing_skills)])
    catalogue.refresh(timeout=1)
    assert [t.name for t in harnesses.prepare()] == ["a"]
    assert (with_skills / "one" / "SKILL.md").is_file()
    assert not missing_skills.exists()


def test_prepare_refuses_a_host_with_no_tool(bare_path, monkeypatch):
    monkeypatch.setattr(harnesses, "AGENTS", [Tool("a", "alpha"), Tool("b", "beta")])
    catalogue.refresh(timeout=1)
    with pytest.raises(harnesses.NoAgentTools, match="alpha"):
        harnesses.prepare()


def test_installed_reads_only_the_catalogue_and_says_when_there_is_none(bare_path, private_harness_catalogue, monkeypatch):
    service_bin, _ = bare_path
    program(service_bin, "alpha")
    tools = [Tool("a", "alpha"), Tool("b", "beta")]
    private_harness_catalogue.unlink()
    with pytest.raises(catalogue.NotSetUp, match="agentop serve"):
        harnesses.installed(tools)
    catalogue.refresh(tools, timeout=1)
    found = harnesses.installed(tools)
    assert [t.name for t in found] == ["a"] and found[0].executable == str(service_bin / "alpha")
    # A tool installed since is not seen until the catalogue is refreshed.
    program(service_bin, "beta")
    assert [t.name for t in harnesses.installed(tools)] == ["a"]
    catalogue.refresh(tools, timeout=1)
    assert [t.name for t in harnesses.installed(tools)] == ["a", "b"]
