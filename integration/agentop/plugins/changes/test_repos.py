import os

import pytest

from agentop.plugins.changes import repos
from testsupport.git import make_repo
from testsupport.git import project as project


def by_path(result):
    return {r["path"]: r for r in result["repos"]}


def test_lists_only_dirty_repositories_down_to_two_levels(project):
    result = repos.changes(str(project))
    assert set(by_path(result)) == {"code/app", "other/app"}
    assert result["clean"] == 1
    assert result["root"] == str(project)
    assert {r["name"] for r in result["repos"]} == {"app"}


def test_a_file_shows_its_staged_unstaged_and_untracked_state(project):
    app = by_path(repos.changes(str(project)))["code/app"]
    rows = {f["path"]: f for f in app["files"]}
    assert rows["a.txt"]["unstaged"] == "M" and rows["a.txt"]["staged"] is None
    assert rows["gone.txt"]["unstaged"] == "D"
    assert rows["new.txt"]["staged"] == "R" and rows["new.txt"]["old_path"] == "old.txt"
    assert rows["fresh.txt"]["untracked"] is True
    assert app["branch"] == "main" and app["total"] == 4


def test_a_session_inside_a_repository_sees_only_its_part(tmp_path):
    repo = make_repo(tmp_path / "repo", **{"sub/x.txt": "1\n"})
    (repo / "a.txt").write_text("2\n")
    (repo / "sub" / "x.txt").write_text("3\n")
    result = repos.changes(str(repo / "sub"))
    assert [(r["path"], r["name"], [f["path"] for f in r["files"]]) for r in result["repos"]] == [("", "repo", ["x.txt"])]


def test_a_nested_repository_is_listed_on_its_own(tmp_path):
    outer = make_repo(tmp_path / "outer")
    inner = make_repo(outer / "inner")
    (inner / "a.txt").write_text("2\n")
    result = by_path(repos.changes(str(outer)))
    assert [f["path"] for f in result["inner"]["files"]] == ["a.txt"]
    # The outer repository sees the inner one as a folder it doesn't track.
    assert [f["path"] for f in result[""]["files"]] == ["inner/"]


def test_links_are_not_followed(tmp_path):
    outside = make_repo(tmp_path / "outside")
    (outside / "a.txt").write_text("2\n")
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside)
    assert repos.changes(str(root))["repos"] == []


def test_a_folder_with_no_repository_or_missing(tmp_path):
    assert repos.changes(str(tmp_path)) == {"root": str(tmp_path), "repos": [], "clean": 0, "unreadable": 0, "truncated": False}
    with pytest.raises(FileNotFoundError):
        repos.changes(str(tmp_path / "missing"))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_an_unreadable_folder_is_counted_and_skipped(project):
    locked = project / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        result = repos.changes(str(project))
    finally:
        locked.chmod(0o755)
    assert result["unreadable"] == 1 and len(result["repos"]) == 2


def test_the_walk_stops_at_its_limits(tmp_path, monkeypatch):
    for i in range(5):
        (make_repo(tmp_path / f"r{i}") / "a.txt").write_text("2\n")
    monkeypatch.setattr(repos, "MAX_REPOS", 3)
    result = repos.changes(str(tmp_path))
    assert len(result["repos"]) == 3 and result["truncated"] is True


def test_a_repository_git_cannot_read_is_shown_with_its_error(tmp_path):
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nowhere\n")
    [row] = repos.changes(str(tmp_path))["repos"]
    assert row["path"] == "broken" and row["error"]
