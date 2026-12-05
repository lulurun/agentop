"""The Changes plugin: dirty repositories found down to two levels, and their diffs through the viewer."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentop import files
from agentop.plugins.changes import repos
from agentop.service.app import create_app
from agentop.service.config import Settings
from agentop.service.identity import Identity
from agentop.service.plugins import DEFAULT_ROOT, PluginHost
from tests.conftest import signed_in
from tests.test_plugins import AUTH, TOKEN, QuietStore


def git(root, *args):
    env = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "-C", str(root), *env, *args], check=True, capture_output=True)


def make_repo(path: Path, **contents) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    for name, text in {"a.txt": "v1\n", **contents}.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    git(path, "add", ".")
    git(path, "commit", "-m", "first")
    return path


@pytest.fixture
def project(tmp_path):
    """A project folder: code/app (dirty), code/lib (clean), other/app (dirty, same name), deep/a/b/repo (too deep)."""
    root = tmp_path / "project"
    app = make_repo(root / "code" / "app", **{"gone.txt": "x\n", "old.txt": "rename me\n" * 20})
    (app / "a.txt").write_text("v2\n")
    (app / "gone.txt").unlink()
    git(app, "mv", "old.txt", "new.txt")
    (app / "fresh.txt").write_text("new\n")
    make_repo(root / "code" / "lib")
    other = make_repo(root / "other" / "app")
    (other / "a.txt").write_text("other\n")
    deep = make_repo(root / "deep" / "a" / "b")
    (deep / "a.txt").write_text("deep\n")
    hidden = make_repo(root / ".hidden")
    (hidden / "a.txt").write_text("hidden\n")
    modules = make_repo(root / "node_modules" / "pkg")
    (modules / "a.txt").write_text("pkg\n")
    return root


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


# Diffs, through files.git_diff with a repository


def test_each_stage_diffs_in_its_own_repository(project):
    root = str(project)
    assert "+v2" in files.git_diff(root, "code/app/a.txt", repo="code/app", stage="unstaged")["text"]
    assert "+other" in files.git_diff(root, "other/app/a.txt", repo="other/app", stage="unstaged")["text"]
    assert "deleted file mode" in files.git_diff(root, "code/app/gone.txt", repo="code/app", stage="unstaged")["text"]
    assert "new file mode" in files.git_diff(root, "code/app/fresh.txt", repo="code/app", stage="untracked")["text"]
    renamed = files.git_diff(root, "code/app/new.txt", repo="code/app", stage="staged", old="code/app/old.txt")["text"]
    assert "rename from old.txt" in renamed
    with pytest.raises(FileNotFoundError):
        files.git_diff(root, "code/app/a.txt", repo="code/app", stage="staged")


@pytest.mark.parametrize(
    "path, repo, error",
    [
        ("other/app/a.txt", "code/app", files.OutsideRoot),  # a file of another repository
        ("../x", "", files.OutsideRoot),
        ("x/a.txt", "..", files.OutsideRoot),
        ("code/a.txt", "code", FileNotFoundError),  # not a repository's top
        ("missing/a.txt", "missing", FileNotFoundError),
    ],
)
def test_a_diff_stays_in_the_repository_named(project, path, repo, error):
    with pytest.raises(error):
        files.git_diff(str(project), path, repo=repo, stage="unstaged")


def test_a_linked_repository_is_refused(project, tmp_path):
    outside = make_repo(tmp_path / "outside")
    (outside / "a.txt").write_text("2\n")
    (project / "link").symlink_to(outside)
    with pytest.raises(files.OutsideRoot):
        files.git_diff(str(project), "link/a.txt", repo="link", stage="unstaged")


# The routes


@pytest.fixture
def client(tmp_path, project):
    root = tmp_path / "plugins"
    for plugin in ("changes", "viewer"):
        shutil.copytree(DEFAULT_ROOT / plugin, root / plugin)
    store = QuietStore()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "home")
    app = create_app(Settings(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as test_client:
        store.set_rows(
            {
                "one": {"id": "one", "tool": "fake", "session_id": "s1", "cwd": str(project), "status": "running"},
                "gone": {"id": "gone", "tool": "fake", "session_id": "s2", "cwd": str(tmp_path / "missing"), "status": "running"},
            }
        )
        yield test_client


def test_the_route_lists_a_sessions_changes(client):
    body = client.get("/api/v2/plugins/changes/changes", params={"session": "one"}, headers=AUTH).json()
    assert {r["path"] for r in body["repos"]} == {"code/app", "other/app"}
    get = lambda session: client.get("/api/v2/plugins/changes/changes", params={"session": session}, headers=AUTH).status_code
    assert get("gone") == 404 and get("nobody") == 404


def test_the_route_needs_a_token(client):
    assert client.get("/api/v2/plugins/changes/changes", params={"session": "one"}).status_code == 401


def test_the_plugin_is_on_by_default_and_fills_the_right_panel(client):
    [info] = [p for p in client.get("/api/v2/plugins", headers=AUTH).json() if p["id"] == "changes"]
    assert info["state"] == "enabled" and info["ui"] == ["right-panel"]


def test_turned_off_its_route_is_gone(client):
    response = client.patch("/api/v2/plugins/changes", json={"enabled": False}, headers=AUTH)
    assert response.json()["state"] == "disabled"
    assert client.get("/api/v2/plugins/changes/changes", params={"session": "one"}, headers=AUTH).status_code == 404


def test_the_viewer_diffs_a_file_in_a_nested_repository(client):
    diff = lambda **p: client.get("/api/v2/plugins/viewer/diff", params={"session": "one", **p}, headers=AUTH)
    body = diff(path="code/app/a.txt", repo="code/app", stage="unstaged").json()
    assert "+v2" in body["text"] and body["absolute"].endswith("code/app/a.txt")
    assert diff(path="other/app/a.txt", repo="code/app", stage="unstaged").status_code == 403
    assert diff(path="code/app/a.txt", repo="code/app", stage="bogus").status_code == 422
    assert diff(path="code/app/a.txt", repo="code/app", stage="staged").status_code == 404


def test_a_project_folder_work_dir_hides_its_records(tmp_path, monkeypatch):
    from agentop.core import Projects
    from agentop.service.plugins import PluginAPI

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "home"))
    folder = Projects.create("alpha", owner="projects").dir
    (folder / "notes.md").write_text("hi")
    assert PluginAPI.inside(folder, "notes.md") == (folder / "notes.md").resolve()
    with pytest.raises(files.OutsideRoot):
        PluginAPI.inside(folder, ".project/project.json")
    with pytest.raises(files.OutsideRoot):
        PluginAPI.inside(folder, "../other")
    outside = tmp_path / "repo"
    (outside / ".project").mkdir(parents=True)
    assert PluginAPI.inside(outside, ".project/x") == (outside / ".project/x").resolve()


def test_an_ended_sessions_work_dir_is_still_found(client, project, monkeypatch):
    from agentop.core import history

    monkeypatch.setattr(history, "record", lambda name: {"id": name, "tool": "fake", "session_id": "s9", "cwd": str(project)} if name == "past" else None)
    body = client.get("/api/v2/plugins/changes/changes", params={"session": "past"}, headers=AUTH).json()
    assert {r["path"] for r in body["repos"]} == {"code/app", "other/app"}
