from __future__ import annotations

from agentop import skills
from tests.support.host import bundle

__all__ = ["bundle"]


def actions(results):
    return {r.name: r.action for r in results}


def test_skills_are_copied_with_a_marker(bundle, tmp_path):
    root = tmp_path / "skills"
    assert actions(skills.install(root)) == {"one": "installed", "two": "installed"}
    assert (root / "one" / "SKILL.md").read_text() == "# one\n"
    assert (root / "one" / skills.MARKER).is_file()
    assert not (root / "not-a-skill").exists()
    assert actions(skills.install(root)) == {"one": "unchanged", "two": "unchanged"}


def test_a_changed_skill_replaces_agentops_copy(bundle, tmp_path):
    root = tmp_path / "skills"
    skills.install(root)
    (bundle / "one" / "SKILL.md").write_text("# one, better\n")
    (root / "two" / "stale.md").write_text("left from an old version")
    assert actions(skills.install(root)) == {"one": "updated", "two": "updated"}
    assert (root / "one" / "SKILL.md").read_text() == "# one, better\n"
    assert not (root / "two" / "stale.md").exists()
    assert (root / "two" / skills.MARKER).is_file()


def test_the_users_own_folders_and_links_are_left_alone(bundle, tmp_path):
    root = tmp_path / "skills"
    (root / "one").mkdir(parents=True)
    (root / "one" / "SKILL.md").write_text("mine")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (root / "two").symlink_to(elsewhere)
    assert actions(skills.install(root)) == {"one": "skipped", "two": "skipped"}
    assert (root / "one" / "SKILL.md").read_text() == "mine"
    assert (root / "two").resolve() == elsewhere


def test_links_to_the_bundle_stay_and_broken_links_are_replaced(bundle, tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    (root / "one").symlink_to(bundle / "one")
    (root / "two").symlink_to(tmp_path / "where-the-repo-used-to-keep-it")
    assert actions(skills.install(root)) == {"one": "linked", "two": "installed"}
    assert not (root / "two").is_symlink()
    assert (root / "two" / "SKILL.md").read_text() == "# two\n"


def test_the_shipped_skills_are_found():
    assert {"handoff", "recall"} <= {p.name for p in skills.bundled()}
