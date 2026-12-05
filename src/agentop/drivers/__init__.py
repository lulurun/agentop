"""Each agent CLI's Driver: how Claude Code, Codex and Antigravity run in tmux and keep their conversations."""

from agentop.core import driver
from agentop.drivers.antigravity import AntigravityDriver
from agentop.drivers.claude import ClaudeDriver
from agentop.drivers.codex import CodexDriver

__all__ = ["AntigravityDriver", "ClaudeDriver", "CodexDriver"]

driver.register(ClaudeDriver(), CodexDriver(), AntigravityDriver())
