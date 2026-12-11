import subprocess
from pathlib import Path

import pytest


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
