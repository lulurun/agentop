"""Actual source CLI subprocesses with captured stdout and native tmux/control sockets."""
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from websockets.sync.client import connect

from agentop.core import tmux
from tests.test_service_live import run_service


@pytest.mark.parametrize("operation", ["core_read", "remote_file"])
def test_source_cli_with_captured_stdout_uses_the_bound_control_channel(fake_agents, tmp_path, operation):
    with run_service() as service:
        row = service.create()
        service.wait_for(row["id"], "running")
        pane = tmux.run("display-message", "-p", "-t", f"={row['id']}:", "#{pane_id}", text=True).stdout.strip()
        url = f"ws://127.0.0.1:{service.port}/api/v2/ws/sessions/{row['id']}/terminal"
        ticket = service.ticket("terminal", row["id"])
        with connect(f"{url}?ticket={ticket}&instance=native-controlled-client") as client:
            source = f"http://127.0.0.1:{service.port}"
            data = bytes(range(256))
            if operation == "remote_file":
                assert service.http.patch("/plugins/remote-send", json={"enabled": True}).status_code == 200
                path = tmp_path / "native.bin"
                path.write_bytes(data)
                arguments = ["remote", "send", "--service", source, "--connection", "Desk", "--session", "Worker", "--file", str(path), "--json"]
            else:
                arguments = ["client-call", "getHosts", "--service", source, "--json"]
            process = subprocess.Popen([sys.executable, "-m", "agentop.cli", *arguments],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       env={**os.environ, "TMUX_PANE": pane, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}, text=True)
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        stdout, stderr = process.communicate(timeout=1)
                        raise AssertionError(f"Source CLI exited before forwarding: {stdout!r} {stderr!r}")
                    try:
                        frame = client.recv(timeout=0.2)
                    except TimeoutError:
                        continue
                    if isinstance(frame, str) and json.loads(frame).get("type") == "client-call":
                        request = json.loads(frame)
                        break
                else:
                    raise AssertionError("Source CLI did not reach the bound client")
                assert request["source"] == row["id"]
                if operation == "remote_file":
                    assert request["method"] == "plugin.remote_send"
                    text, session, host, scope = request["arguments"]
                    assert session == "Worker" and host == "Desk" and scope == {"where": "Sessions"}
                    assert base64.b64decode(text.split("\n\n", 1)[1]) == data
                else:
                    assert request["method"] == "getHosts" and request["arguments"] == []
                client.send(json.dumps({"type": "client-result", "id": request["id"], "result": {"status": "ok", "value": "controlled client receipt"}}))
                stdout, stderr = process.communicate(timeout=5)
                assert process.returncode == 0, stderr
                assert json.loads(stdout)["value"] == "controlled client receipt"
                assert "\x1b" not in stdout
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=5)
