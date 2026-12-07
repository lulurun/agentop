"""The specs' own look at tmux. Nothing here uses agentop, so it can't share a fault with what it checks."""

import subprocess

import psutil

SOCKET = "spec"


def command(*args: str) -> list[str]:
    return ["tmux", "-L", SOCKET, *args]


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(command(*args), capture_output=True, text=True, timeout=10, check=False)


def has(session: str) -> bool:
    return run("has-session", "-t", f"={session}").returncode == 0


def screen(session: str, history: bool = False) -> str:
    """What the session shows now; with `history`, what scrolled off above it too."""
    return run("capture-pane", "-p", "-t", f"={session}:", *(["-S", "-"] if history else [])).stdout


def kill(session: str) -> None:
    run("kill-session", "-t", f"={session}")


def kill_server() -> None:
    run("kill-server")


def pane(session: str) -> str:
    """The pane's ID, which is `$TMUX_PANE` inside it."""
    return run("display-message", "-p", "-t", f"={session}:", "#{pane_id}").stdout.strip()


def processes(session: str) -> list[psutil.Process]:
    """The pane's shell, then everything running under it."""
    pid = run("display-message", "-p", "-t", f"={session}:", "#{pane_pid}").stdout.strip()
    try:
        shell = psutil.Process(int(pid))
        return [shell, *shell.children(recursive=True)]
    except (ValueError, psutil.Error):
        return []


def version() -> str:
    return subprocess.run(["tmux", "-V"], capture_output=True, text=True, check=False).stdout.strip()
