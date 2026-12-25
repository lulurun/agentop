"""Dialogue orchestrator: relays messages between two actors until done."""

from __future__ import annotations

import logging
import os
import threading

from agentop import procid

from .actor import Actor
from .host import tell as tell_host
from .model import Dialogue, end_note
from .parser import ResponseParser
from .status import DialogueStatus, ReceiveStatus

_PARSER = ResponseParser()

LOG = logging.getLogger(__name__)

_MAX_RETRIES = 2  # retries after first attempt = up to 3 total receives per turn

_PROTOCOL_RULE = f"""\
OUTPUT FORMAT (mandatory): Do all your thinking freely. When ready to send \
your message, wrap it in BEGIN/END delimiters at the very end.

Your values for this turn: name={{name}}, turn={{turn}}, nonce={{nonce}}

Delimiter format (NAME / TURN / NONCE are placeholders — replace them with \
your exact values above):

--- BEGIN NAME turn:TURN nonce:NONCE status:{ReceiveStatus.CONTINUE} ---
your message here
--- END NAME turn:TURN nonce:NONCE status:{ReceiveStatus.CONTINUE} ---

To signal you are completely done, change status:{ReceiveStatus.CONTINUE} to \
status:{ReceiveStatus.COMPLETE} in both delimiter lines.

Rules:
- Replace NAME, TURN, NONCE with the exact values shown above.
- Everything outside the delimiters is your private workspace and is not forwarded.\
"""

_RECOVERY_PROMPT = f"""\
Your previous response did not contain the required BEGIN/END delimiters. \
Re-send your message now using your exact values: \
name={{name}}, turn={{turn}}, nonce={{nonce}}

--- BEGIN NAME turn:TURN nonce:NONCE status:{ReceiveStatus.CONTINUE} ---
your message here
--- END NAME turn:TURN nonce:NONCE status:{ReceiveStatus.CONTINUE} ---\
"""


def _new_nonce() -> str:
    return os.urandom(4).hex()


def _format_rule(name: str, turn: int, nonce: str) -> str:
    return _PROTOCOL_RULE.format(turn=turn, name=name, nonce=nonce)


def _recovery_prompt(name: str, turn: int, nonce: str) -> str:
    return _RECOVERY_PROMPT.format(turn=turn, name=name, nonce=nonce)


def _fmt(d: Dialogue) -> dict:
    return dict(
        name_a=d.instance_a.actor.name,
        name_b=d.instance_b.actor.name,
        brief=d.topic,
        topic=d.topic,  # backward compat for legacy scenario prompts
        progress_file=d.progress_path(),
    )


def _prompt_a(d: Dialogue, turn: int, nonce: str) -> str:
    fmt = _fmt(d)
    rule = _format_rule(d.instance_a.actor.name, turn, nonce)
    parts = [d.role_a.format(**fmt)]
    if d.opening:
        parts.append(d.opening.format(**fmt))
    parts.append(rule)
    return "\n\n".join(parts)


def _prompt_b(d: Dialogue, turn: int, nonce: str) -> str:
    fmt = _fmt(d)
    rule = _format_rule(d.instance_b.actor.name, turn, nonce)
    return d.role_b.format(**fmt) + "\n\n" + rule


class DialogueOrchestrator(threading.Thread):
    def __init__(self, dialogue: Dialogue):
        super().__init__(daemon=True, name=f"dialogue-{dialogue.id}")
        self.dialogue = dialogue
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        # Its own identity goes in with its first write, so a stop never finds it running with no PID.
        # A dialogue stopped or removed before this starts is not brought back.
        me = os.getpid()
        fields = {"status": DialogueStatus.RUNNING, "pid": me, "pid_started": procid.started_of(me)}
        if not self.dialogue.meta.update_when(lambda m: m.status in (DialogueStatus.STARTING, DialogueStatus.RUNNING), fields):
            return
        try:
            self._loop()
        except Exception as exc:
            LOG.error("Loop for dialogue %s error: %s", self.dialogue.id, exc)
            self.dialogue.update({"status": DialogueStatus.ERROR, "error": str(exc), "pid": None, "pid_started": None})
        else:
            if self.dialogue.status == DialogueStatus.RUNNING:
                # _loop returned without setting a more specific terminal status itself.
                dialogue_status = DialogueStatus.STOPPED if self._stop.is_set() else DialogueStatus.COMPLETED
                self.dialogue.update({"status": dialogue_status, "pid": None, "pid_started": None})
            else:
                self.dialogue.update({"pid": None, "pid_started": None})

        if self.dialogue.status in (DialogueStatus.COMPLETED, DialogueStatus.STOPPED):
            self._close_sessions()
        if not self._stop.is_set():
            tell_host(self.dialogue.meta._dir().name, end_note(self.dialogue.meta))

    def _close_sessions(self) -> None:
        """Send /exit and kill the tmux session for each actor. Safe to call once everything is logged."""
        for instance in (self.dialogue.instance_a, self.dialogue.instance_b):
            try:
                instance.stop()
            except Exception as exc:
                LOG.warning("Failed to close session %s: %s", instance.session, exc)

    def _receive_with_retry(self, actor: Actor, turn: int, nonce: str) -> tuple[str, ReceiveStatus] | None:
        """Receive from actor, retrying up to _MAX_RETRIES times on delimiter not found."""
        for attempt in range(_MAX_RETRIES + 1):
            if self._stop.is_set():
                return None
            raw = actor.receive()
            if raw is None:
                return None  # timeout / stop
            body, receive_status = _PARSER.parse(raw, actor.name, turn, nonce)
            if receive_status != ReceiveStatus.DELIMITER_NOT_FOUND_WILL_RETRY:
                return (body, receive_status)
            if attempt < _MAX_RETRIES:
                LOG.warning(
                    "[%s] turn:%d attempt:%d delimiter not found — sending recovery prompt",
                    actor.name,
                    turn,
                    attempt + 1,
                )
                actor.send(_recovery_prompt(actor.name, turn, nonce))
        LOG.error("[%s] turn:%d exhausted retries", actor.name, turn)
        return ("", ReceiveStatus.DELIMITER_NOT_FOUND_RETRIES_EXHAUSTED)

    def _loop(self) -> None:
        d = self.dialogue
        d.instance_a.attach(self._stop)
        d.instance_b.attach(self._stop)

        # Wait for both panes to settle (boot splash, MCP server startup, etc.)
        # before sending the first prompt. A still-booting CLI can silently
        # drop a large paste — e.g. codex's input box stays on its default
        # placeholder if the paste lands before it's ready to receive input.
        # receive() already implements idle-polling; call it here purely to
        # wait, discarding whatever boot-time scrollback it returns.
        if d.instance_a.actor.receive() is None or d.instance_b.actor.receive() is None:
            return  # stopped during boot wait

        # Turn 1: initialize actor_a with its role + protocol rule
        current_nonce = _new_nonce()
        d.instance_a.actor.send(_prompt_a(d, turn=1, nonce=current_nonce))

        actor, other = d.instance_a.actor, d.instance_b.actor
        b_initialized = False
        turn = 1

        for _ in range(d.max_turns):
            if self._stop.is_set():
                break

            result = self._receive_with_retry(actor, turn, current_nonce)

            if result is None:
                break

            body, receive_status = result

            if receive_status == ReceiveStatus.DELIMITER_NOT_FOUND_RETRIES_EXHAUSTED:
                d.update(
                    {
                        "status": DialogueStatus.AGENT_REPEATEDLY_MISSING_DELIMITER,
                        "error": f"actor {actor.name} turn {turn} exhausted retries",
                    }
                )
                break

            side = "a" if actor is d.instance_a.actor else "b"
            try:
                d.meta.record_turn(turn, side, actor.name, str(receive_status), body)
            except OSError as exc:
                LOG.warning("Could not record turn %d: %s", turn, exc)

            if receive_status == ReceiveStatus.COMPLETE:
                LOG.info("dialogue %s complete signal from %s turn %d", d.id, actor.name, turn)
                break

            turn += 1
            current_nonce = _new_nonce()

            if other is d.instance_b.actor and not b_initialized:
                # Prepend actor_b's role + protocol rule on first contact
                msg = _prompt_b(d, turn=turn, nonce=current_nonce) + "\n\n" + body
                b_initialized = True
            else:
                msg = body + "\n\n" + _format_rule(other.name, turn, current_nonce)

            other.send(msg)
            actor, other = other, actor
