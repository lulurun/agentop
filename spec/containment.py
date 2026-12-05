"""A bubblewrap view of the host where only the spec workspace can be written.

Agent CLIs start their own updaters whatever the environment says, so the kernel has to refuse the writes.
"""

import os
import shutil
import subprocess
from pathlib import Path


class Containment:
    def __init__(self, workspace: Path, scratch: Path, binary: str = "agy"):
        """`binary`, when installed, is swapped for a copy under `scratch` at its own path."""
        self.workspace, self.scratch = workspace, scratch
        found = shutil.which(binary)
        self.host = Path(os.path.realpath(found)) if found else None
        self.copy = scratch / "bin" / binary

    def prepare(self) -> None:
        assert shutil.which("bwrap"), "this spec needs bubblewrap (bwrap) to keep agent updaters off the host"
        (self.scratch / "tmp").mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.host:
            self.copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.host, self.copy)

    def command(self, *argv: str) -> list[str]:
        swap = ["--bind", str(self.copy), str(self.host)] if self.host else []
        return ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev",
                "--bind", str(self.workspace), str(self.workspace),
                "--bind", str(self.scratch / "tmp"), "/tmp", *swap,
                # A bus service would write on the sandbox's behalf.
                "--unsetenv", "DBUS_SESSION_BUS_ADDRESS", "--", *argv]

    def verify(self) -> dict:
        """Try to write outside the workspace from inside. Raises AssertionError if anything can."""
        home = Path.home()
        targets = [home, home / ".gemini", home / ".cache", Path("/usr/local")]
        if self.host:
            targets.append(self.host.parent)
        script = 'for d; do p="$d/.agentop-spec-probe"; (: > "$p") 2>/dev/null && { rm -f "$p"; echo "$d"; }; done; :'

        def run(*argv):
            return subprocess.run(self.command(*argv), capture_output=True, text=True, timeout=30, check=True).stdout

        writable = run("sh", "-c", script, "sh", *(str(t) for t in targets if t.is_dir())).split()
        assert not writable, f"writable from inside the sandbox: {writable}"
        facts = {"read_only": [str(t) for t in targets if t.is_dir()]}
        if self.host:
            inside = int(run("stat", "-c", "%i", str(self.host)))
            assert inside == self.copy.stat().st_ino != self.host.stat().st_ino, "the host binary isn't swapped out"
            facts |= {"host_binary": str(self.host), "runs_copy": str(self.copy), "copy_inode": inside}
        return facts

    def host_state(self) -> dict | None:
        """The host binary as it is outside, to show it was left alone."""
        if not self.host:
            return None
        info = self.host.stat()
        digest = subprocess.run(["sha256sum", str(self.host)], capture_output=True, text=True, check=True).stdout.split()[0]
        return {"inode": info.st_ino, "mtime": info.st_mtime, "size": info.st_size, "sha256": digest}
