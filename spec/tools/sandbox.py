"""A bubblewrap view of the host where only the run's folder can be written. Without bwrap, commands run as they are.

Agent CLIs start their own updaters whatever the environment says, so the kernel has to refuse the writes.
"""

import os
import shutil
import subprocess
from pathlib import Path


class Sandbox:
    def __init__(self, workspace: Path, scratch: Path, binary: str = "agy"):
        """`binary`, when installed, is swapped for a copy under `scratch` at its own path."""
        self.workspace, self.scratch = workspace, scratch
        found = shutil.which(binary)
        self.host = Path(os.path.realpath(found)) if found else None
        self.copy = scratch / "bin" / binary
        self.available = shutil.which("bwrap") is not None

    def prepare(self) -> None:
        if not self.available:
            return
        (self.scratch / "tmp").mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.host:
            self.copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.host, self.copy)

    def command(self, *argv: str) -> list[str]:
        if not self.available:
            return list(argv)
        swap = ["--bind", str(self.copy), str(self.host)] if self.host else []
        return ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev",
                # /tmp first, so a workspace inside it stays visible.
                "--bind", str(self.scratch / "tmp"), "/tmp",
                "--bind", str(self.workspace), str(self.workspace), *swap,
                # A bus service would write on the sandbox's behalf.
                "--unsetenv", "DBUS_SESSION_BUS_ADDRESS", "--", *argv]

    def verify(self) -> None:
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
        if self.host:
            inside = int(run("stat", "-c", "%i", str(self.host)))
            assert inside == self.copy.stat().st_ino != self.host.stat().st_ino, "the host binary isn't swapped out"
