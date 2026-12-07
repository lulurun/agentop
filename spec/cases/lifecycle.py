"""The core can start, prompt, clear and quit an agent CLI."""

from agentop.harnesses.base import Harness
from tools import tmux
from tools.bench import Bench, riddle, wait
from tools.isolation import SHELL_PROMPT


def run(bench: Bench, harness: Harness) -> None:
    session = bench.start(harness)
    assert tmux.has(session.id), "there is no such tmux session"

    def agent_alive():
        return session.pid in [p.pid for p in tmux.processes(session.id)[1:]]

    assert agent_alive(), "the process the core reported isn't running under the tmux pane"
    bench.step("its tmux session exists, with the agent running in it")

    prompt, answer = riddle()
    session.send(prompt)
    wait("the prompt and the agent's answer on screen", lambda: bench.shows(session, prompt, answer, history=False), "response")
    bench.settle(session)
    assert bench.shows(session, answer, history=False), "the answer left the screen by itself, so clearing would prove nothing"
    bench.step("core sent a prompt; the screen shows it and the agent's answer")

    session.clear()
    wait("the exchange gone from the screen",
         lambda: not any(bench.shows(session, text, history=False) for text in (prompt, answer)))
    bench.settle(session, "control")
    assert agent_alive(), "clear ended the agent"
    bench.step("core cleared the context; the exchange is gone and the agent still runs")

    session.quit()
    wait("the shell's prompt, with the agent gone",
         lambda: tmux.screen(session.id).rstrip().endswith(SHELL_PROMPT) and len(tmux.processes(session.id)) == 1)
    bench.step("core quit the agent; its tmux session is back at the shell")

    tmux.kill(session.id)
    assert not tmux.has(session.id), "the tmux session couldn't be closed"
    bench.step("the spec closed the tmux session")
