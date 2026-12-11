import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentop import harnesses
from agentop.api import create_app
from agentop.service.v3.common.instance import Config, Identity
from agentop.service.v3.common.plugins import DEFAULT_ROOT, PluginHost
from testsupport.fixtures import signed_in
from testsupport.service import AUTH, TOKEN, QuietStream
from testsupport.viewer import PNG
from testsupport.viewer import agent as agent


@pytest.fixture
def client(tmp_path, agent):
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "viewer", root / "viewer")
    shutil.copytree(DEFAULT_ROOT / "files", root / "files")
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    (work / "src" / "a.py").write_text("print(1)\n")
    (work / "blob.bin").write_bytes(b"\0\1\2")
    (tmp_path / "outside.txt").write_text("no")
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "home")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as test_client:
        store.set_rows(
            {
                "one": {
                    "id": "one",
                    "tool": "fake",
                    "session_id": "s1",
                    "cwd": str(work),
                    "status": "running",
                }
            }
        )
        yield test_client


def test_core_lists_a_sessions_transcripts(client):
    response = client.get("/api/v3/plugin/viewer/transcripts", params={"session": "one"}, headers=AUTH)
    assert response.status_code == 200
    assert [f["path"] for f in response.json()["files"]] == [
        "s1.jsonl",
        "s1/subagents/a.jsonl",
    ]


def read(client, **params):
    return client.get(
        "/api/v3/plugin/viewer/file", params={"session": "one", **params}, headers=AUTH
    )


def test_reads_a_file_in_the_working_directory(client):
    body = read(client, path="src/a.py").json()
    assert body["text"] == "print(1)\n"
    assert body["binary"] is False and body["truncated"] is False


def test_reads_a_transcript(client):
    assert (
        read(client, path="s1.jsonl", source="transcript").json()["text"]
        == '{"type": "user"}\n'
    )


def test_binary_files_have_no_text(client):
    body = read(client, path="blob.bin").json()
    assert body["binary"] is True and body["text"] == ""


@pytest.mark.parametrize(
    "params, status",
    [
        ({"path": "../outside.txt"}, 403),
        ({"path": "missing.txt"}, 404),
        ({"path": "src"}, 404),
        ({"path": "../secret.txt", "source": "transcript"}, 404),
        ({"path": "x", "source": "elsewhere"}, 422),
        ({"path": "src/a.py", "session": "nobody"}, 404),
    ],
)
def test_refuses_what_is_not_the_sessions(client, params, status):
    assert read(client, **params).status_code == status


def test_a_changed_file_reads_as_a_diff(client):
    work = Path(read(client, path="src/a.py").json()["absolute"]).parent.parent
    for args in (["init"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@x", "commit", "-m", "x"]):
        subprocess.run(["git", "-C", str(work), *args], check=True, capture_output=True)
    (work / "src" / "a.py").write_text("print(2)\n")
    diff = lambda path: client.get("/api/v3/plugin/viewer/diff", params={"session": "one", "path": path}, headers=AUTH)
    body = diff("src/a.py").json()
    assert "-print(1)\n+print(2)\n" in body["text"]
    assert body["absolute"] == str(work / "src" / "a.py")
    assert diff("blob.bin").status_code == 404
    assert diff("../outside.txt").status_code == 403


def image(client, **params):
    return client.get("/api/v3/plugin/viewer/image", params={"session": "one", **params}, headers=AUTH)


def test_an_image_comes_as_data(client):
    work = Path(read(client, path="src/a.py").json()["absolute"]).parent.parent
    (work / "docs").mkdir()
    (work / "docs" / "shot.PNG").write_bytes(PNG)
    body = image(client, path="docs/shot.PNG").json()
    assert body["type"] == "image/png" and body["size"] == len(PNG)
    assert body["absolute"] == str(work / "docs" / "shot.PNG")
    import base64

    assert base64.b64decode(body["data"]) == PNG


@pytest.mark.parametrize(
    "params, status",
    [
        ({"path": "src/a.py"}, 415),
        ({"path": "../outside.png"}, 403),
        ({"path": "missing.png"}, 404),
        ({"path": "x.png", "session": "nobody"}, 404),
    ],
)
def test_only_the_sessions_images_are_served(client, params, status):
    assert image(client, **params).status_code == status


@pytest.fixture
def claude_client(tmp_path, monkeypatch):
    from agentop.harnesses import claude as claude_mod

    projects = tmp_path / ".claude" / "projects"
    (projects / "-work").mkdir(parents=True)
    log = projects / "-work" / "c1.jsonl"
    record = {"sessionId": "c1", "cwd": "/work", "timestamp": "2026-11-01T10:00:00Z"}
    log.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {
                    **record,
                    "type": "user",
                    "uuid": "u1",
                    "message": {"role": "user", "content": "who sent the link?"},
                },
                {
                    **record,
                    "type": "assistant",
                    "uuid": "a1",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "t", "name": "Bash", "input": {}}
                        ]
                    },
                },
                {
                    **record,
                    "type": "assistant",
                    "uuid": "a2",
                    "message": {
                        "content": [
                            {"type": "text", "text": "Yamada, https://example.com"}
                        ]
                    },
                },
            ]
        )
        + "\n"
    )
    (projects / "-work" / "notes.txt").write_text("not a transcript")
    claude = claude_mod.ClaudeHarness(home=tmp_path)
    monkeypatch.setattr(harnesses, "AGENTS", [claude if a.name == "claude" else a for a in harnesses.AGENTS])
    root = tmp_path / "plugins"
    shutil.copytree(DEFAULT_ROOT / "viewer", root / "viewer")
    shutil.copytree(DEFAULT_ROOT / "files", root / "files")
    store = QuietStream()
    host = PluginHost(store, roots=[root], data_dir=tmp_path / "home")
    app = create_app(Config(), Identity("service-token", "iid", "test"), store, host, clients=signed_in(TOKEN))
    with TestClient(app) as test_client:
        store.set_rows(
            {
                "one": {
                    "id": "one",
                    "tool": "claude",
                    "session_id": "c1",
                    "cwd": str(tmp_path),
                    "status": "running",
                }
            }
        )
        yield test_client


def test_a_transcript_reads_as_a_conversation(claude_client):
    file = claude_client.get(
        "/api/v3/plugin/viewer/file",
        params={"session": "one", "path": "c1.jsonl", "source": "transcript"},
        headers=AUTH,
    )
    assert file.json()["conversation"] is True
    response = claude_client.get(
        "/api/v3/plugin/viewer/conversation",
        params={"session": "one", "path": "c1.jsonl"},
        headers=AUTH,
    )
    body = response.json()
    assert body["total"] == 2
    assert [(m["role"], m["text"]) for m in body["messages"]] == [
        ("user", "who sent the link?"),
        ("assistant", "Yamada, https://example.com"),
    ]


def test_only_a_listed_transcript_reads_as_a_conversation(claude_client):
    for path in ("notes.txt", "../c1.jsonl", "other.jsonl"):
        response = claude_client.get(
            "/api/v3/plugin/viewer/conversation",
            params={"session": "one", "path": path},
            headers=AUTH,
        )
        assert response.status_code == 404


def test_claudes_memory_folder_is_listed_and_read(claude_client, tmp_path):
    memory = tmp_path / ".claude" / "projects" / "-work" / "memory"
    memory.mkdir()
    (memory / "MEMORY.md").write_text("- a note\n")
    listing = claude_client.get("/api/v3/plugin/files/list", params={"session": "one", "source": "memory"}, headers=AUTH).json()
    assert listing["root"] == str(memory)
    assert [e["name"] for e in listing["entries"]] == ["MEMORY.md"]
    read = lambda path: claude_client.get(
        "/api/v3/plugin/viewer/file", params={"session": "one", "path": path, "source": "memory"}, headers=AUTH
    )
    assert read("MEMORY.md").json()["text"] == "- a note\n"
    # The logs beside it are not the notes.
    assert read("../c1.jsonl").status_code == 403


def test_a_tool_without_a_memory_folder_has_none(client):
    assert client.get("/api/v3/plugin/files/list", params={"session": "one", "source": "memory"}, headers=AUTH).status_code == 404
    response = client.get(
        "/api/v3/plugin/viewer/file", params={"session": "one", "path": "s1.jsonl", "source": "memory"}, headers=AUTH
    )
    assert response.status_code == 404


def test_a_claude_project_without_notes_has_no_memory_folder(claude_client):
    assert claude_client.get("/api/v3/plugin/files/list", params={"session": "one", "source": "memory"}, headers=AUTH).status_code == 404
