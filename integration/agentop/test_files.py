
import pytest

from agentop import files
from testsupport.git import git, make_repo
from testsupport.git import project as project


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    (root / ".gitignore").write_text("ignored.txt\nbuild/\n")
    (root / "kept.txt").write_text("v1\n")
    (root / "gone.txt").write_text("v1\n")
    (root / "old-name.txt").write_text("rename me\n" * 20)
    (root / "sub").mkdir()
    (root / "sub/inner.txt").write_text("x")
    git(root, "add", ".")
    git(root, "commit", "-m", "first")
    return root


def names(listing):
    return [e["name"] for e in listing["entries"]]


def test_lists_folders_first_and_hides_ignored(repo):
    (repo / "ignored.txt").write_text("x")
    (repo / "build").mkdir()
    listing = files.list_directory(str(repo))
    assert names(listing) == ["sub", ".gitignore", "gone.txt", "kept.txt", "old-name.txt"]
    assert listing["entries"][0]["is_dir"]


def test_lists_a_subdirectory_with_paths_from_the_root(repo):
    listing = files.list_directory(str(repo), "sub")
    assert listing["path"] == "sub"
    assert listing["entries"][0]["path"] == "sub/inner.txt"


def test_outside_a_repository_nothing_is_ignored(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    assert names(files.list_directory(str(tmp_path))) == ["a.txt"]


@pytest.mark.parametrize("path", ["..", "../..", "sub/../..", "/etc", "../repo-sibling"])
def test_paths_cannot_leave_the_root(repo, path):
    (repo.parent / "repo-sibling").mkdir()
    (repo / "x").mkdir(exist_ok=True)
    if path == "/etc":
        # An absolute path is taken as relative to the root, so it is merely missing.
        with pytest.raises(FileNotFoundError):
            files.list_directory(str(repo), path)
    else:
        with pytest.raises(files.OutsideRoot):
            files.list_directory(str(repo), path)


def test_a_symlink_cannot_lead_out_of_the_root(repo, tmp_path):
    (tmp_path / "secret").mkdir()
    (repo / "escape").symlink_to(tmp_path / "secret")
    with pytest.raises(files.OutsideRoot):
        files.list_directory(str(repo), "escape")
    entry = next(e for e in files.list_directory(str(repo))["entries"] if e["name"] == "escape")
    assert entry["is_link"] and not entry["is_dir"]


def test_long_listings_are_cut_short(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "MAX_ENTRIES", 2)
    for name in "abc":
        (tmp_path / name).write_text("x")
    listing = files.list_directory(str(tmp_path))
    assert len(listing["entries"]) == 2 and listing["truncated"]


def test_looking_at_a_repository_runs_nothing_from_it(repo, tmp_path):
    marker = tmp_path / "ran"
    git(repo, "config", "core.fsmonitor", f"touch {marker}; false")
    assert files.git(repo, "status").returncode == 0
    assert not marker.exists()


def test_a_modified_file_diffs_against_head(repo):
    (repo / "kept.txt").write_text("v2\n")
    diff = files.git_diff(str(repo), "kept.txt")
    assert "-v1\n+v2\n" in diff["text"]
    assert not diff["binary"] and not diff["truncated"]


def test_a_staged_change_is_in_the_diff_too(repo):
    (repo / "kept.txt").write_text("v2\n")
    git(repo, "add", "kept.txt")
    assert "+v2" in files.git_diff(str(repo), "kept.txt")["text"]


def test_a_deleted_file_diffs_as_removed(repo):
    (repo / "gone.txt").unlink()
    assert "deleted file mode" in files.git_diff(str(repo), "gone.txt")["text"]


def test_an_untracked_file_diffs_as_added(repo):
    (repo / "sub" / "new.txt").write_text("hello\n")
    diff = files.git_diff(str(repo / "sub"), "new.txt")
    assert "new file mode" in diff["text"] and "+hello" in diff["text"]


def test_a_binary_change_is_marked(repo):
    (repo / "kept.txt").write_bytes(b"\0\1\2")
    assert files.git_diff(str(repo), "kept.txt")["binary"]


@pytest.mark.parametrize("path", ["kept.txt", "ignored.txt", "missing.txt"])
def test_no_change_has_no_diff(repo, path):
    (repo / "ignored.txt").write_text("x")
    with pytest.raises(FileNotFoundError):
        files.git_diff(str(repo), path)


def test_a_diff_cannot_leave_the_root(repo):
    with pytest.raises(files.OutsideRoot):
        files.git_diff(str(repo / "sub"), "../kept.txt")


def test_outside_a_repository_there_is_no_diff(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    with pytest.raises(FileNotFoundError):
        files.git_diff(str(tmp_path), "a.txt")


def test_a_long_diff_ends_on_a_whole_line(repo):
    (repo / "kept.txt").write_text("line\n" * 1000)
    diff = files.git_diff(str(repo), "kept.txt", max_bytes=500)
    assert diff["truncated"] and diff["text"].endswith("\n") and len(diff["text"]) <= 500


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
