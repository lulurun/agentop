"""Sessions and projects: agents run in tmux, their status, and the record of each one agentop started. See docs/0_02_core.md."""

import importlib

# The interface, by the module that defines each name. Loaded on first use, so importing one of the core's modules
# doesn't load them all; a from-import of a submodule not loaded yet asks __getattr__ first, so it must not load these for those.
_EXPORTS = {
    "agentop.core.sessions": ("Sessions",),
    "agentop.core.projects": ("Projects",),
    "agentop.core.session": ("Session",),
    "agentop.core.past_session": ("PastSession",),
    "agentop.core.project": ("Project",),
    "agentop.core.models": (
        "ClearResult", "NotReady", "OpsError", "PROMPT_MAX_CHARS", "ProjectError", "ProjectInfo", "ProjectNotFound",
        "PromptNotSubmitted",
        "ProjectState", "ScreenReading", "Sent", "SessionInfo", "SessionNotFound", "SessionState", "StartFailed", "StartFailure", "StartResult",
        "StateInfo", "StopResult", "UNSAFE_CONTROL",
    ),
    "agentop.core.harness": ("Harness", "TypingBusy"),
    "agentop.core.events": ("Event",),
    "agentop.core.launch": ("redact", "start_within"),
    "agentop.core.tracker": ("SessionTracker",),
    "agentop.core.conversation": ("Message",),
    "agentop.core.transcripts": ("read_conversation",),
    "agentop.core.status.health": ("Health", "safe_evidence", "wording"),
    "agentop.core.status.observe": ("HealthObserver", "HealthTarget"),
}
_API = frozenset(name for names in _EXPORTS.values() for name in names)


def __getattr__(name: str):
    for module, names in _EXPORTS.items():
        if name in names:
            return getattr(importlib.import_module(module), name)
    raise AttributeError(f"module 'agentop.core' has no attribute {name!r}")
