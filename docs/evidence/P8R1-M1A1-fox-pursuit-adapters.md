# P8R1 M1A1 · Fox pursuit and CLI submission

Implementation commit `9d5143b`. Relay recorded P7_M2A1-1 as accepted under its original criteria with report `P7_M2A1-1:1`, no pending report, and verified Worker cleanup including process exit and tmux absence. The implementation follows `b0d34b9`, its evidence `162a9ea`, the accepted UI `7e18c06`, and the owner policy `0f78176`. Tag `v3.3.0` still points to `8dd9a99`.

## Original paths and reproduction

At `0f78176`, Projects' `wake.clear` called `Pane.type("/clear")` → `AgentCli.deliver` → `AgentCli.send_text`. It held the typing lock, left tmux copy mode, bracket-pasted the command, called the adapter's `settle_paste`, and sent Enter as a separate tmux command. Projects then observed the outcome in its own wake logic. Relay's `boundary._clear` verified its pinned Fox pane, then called `PromptPane.clear_context`, which loaded `b"/clear\n"` into one unbracketed tmux buffer and pasted it with `-d`. It bypassed the adapter. On tmux, that legacy paste translates the LF to CR; the CR still arrives in the same stream as the command characters.

The disposable runs used Codex CLI **0.174.0**, Claude Code **2.1.336**, and tmux **3.7c**. The working directory was a temporary empty git repository. Both sessions were created on the private `relay-p8-lab` socket.

```sh
lab=$(mktemp -d /tmp/relay-p8.XXXXXX)
git -C "$lab" init -q
tmux -L relay-p8-lab -f /dev/null new-session -d -s codex -x 110 -y 32 -c "$lab" \
  'env -u CODEX_THREAD_ID -u AGENTOP_SESSION codex -c features.hooks=false'
tmux -L relay-p8-lab new-session -d -s claude -x 110 -y 32 -c "$lab" \
  'env -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u AGENTOP_SESSION claude --setting-sources "" --settings '"'"'{"disableAllHooks":true}'"'"''
```

For Codex, selected “Run without daemon this time” and trusted the disposable folder. For Claude, trusted the disposable folder. Each CLI was seeded with a uniquely identifiable prompt and, for the final comparisons, a corresponding model reply. The legacy trial used:

```sh
for tool in codex claude; do
  printf '/clear\n' | tmux -L relay-p8-lab load-buffer -b trial -
  tmux -L relay-p8-lab paste-buffer -d -b trial -t "$tool"
done
tmux -L relay-p8-lab send-keys -t codex -l P8-EDITABLE-LINE
tmux -L relay-p8-lab capture-pane -pt codex
tmux -L relay-p8-lab capture-pane -pt claude
```

- **Codex.** The old reply remained visible, and the editor showed `› /clear` followed by an indented `P8-EDITABLE-LINE`. In the earlier trial, pressing a separate Enter on the stranded `/clear` cleared the conversation. This demonstrates that the bundled paste could insert an editable newline. The likely explanation is Codex's handling of rapid input as a paste burst. The experiments did not trace its internal input classifier.
- **Claude.** The same bundled paste removed the previous prompt and reply and left a blank editor below the displayed `/clear` command. The editable-newline failure did not reproduce in this version of Claude.
- **Split submission.** Loading `printf '/clear'` and `printf '\r'` into separate buffers and then running `paste-buffer -dpr -b trial -t "$tool" \; paste-buffer -dr -b enter -t "$tool"` cleared each CLI. An early Claude trial without a pause between clear and the follow-up produced `Unknown command: /clearReply`. With the adapter's fixed settling delay, the follow-up was a distinct request. A Codex trial that cleared as soon as the assistant reply appeared produced `'/clear' is disabled while a task is in progress`. The successful trials waited for the turn to finish.
- **Read-only viewer.** Attached `tmux -L relay-p8-lab attach-session -r -t "$tool"` via a PTY and confirmed `#{client_readonly}=1`. The old `tmux -L relay-p8-lab send-keys -t "=$tool:" Enter` returned 1 for both CLIs. With the new transport, both executed `Pane(agent, tool).type("/clear")`, answered the `P8-<tool>-coordinator` prompt, executed the pinned adapter clear, and answered `P8-<tool>-readonly-after` with the viewer still attached. The prior prompt was absent in the new conversation.

The final source-backed clear was invoked with `AGENTOP_TMUX_SOCKET=relay-p8-lab PYTHONPATH=src python` using:

```python
from agentop.agentclis import get_agent
from agentop.agentclis.base import typing
from agentop.plugins.projects.wake import Pane
from agentop.tmux import PromptPane

agent = get_agent(tool)
with typing(tool):
    terminal = PromptPane.active(tool, lambda: True).for_relay(tool)
    agent.clear_context(terminal)
Pane(agent, tool).type(f"Reply with P8-{tool}-readonly-after only.")
```

Detached final runs also showed actual model replies before and after clearing. Codex recorded `P8-codex-final-before` in conversation `01a2416e-ad20-7b53-ac0f-a59c23de3b00` and `P8-codex-final-after` in `01a2416f-4fb1-7a90-a8d8-4071149d6967`. Claude recorded `P8-claude-final-before` in `487acb70-18e5-45d1-901a-eb5e39091868` and `P8-claude-final-after` in `d797b929-daa2-4e21-8952-bb1a1aca7ea1`. These observations were development checks on the disposable sessions.

## Relay behavior and verification

- An accepted Worker report or verified direct completion records evidence fingerprints, the action outcome and an actionable recovery head. Relay may make a single clear submission after the same registered Fox process reaches a safe turn boundary. It validates process generation, current turn, pane identity, empty input, owner typing and attachments. The opportunity is consumed durably before sending. The transport queues a bracketed command and a separate Enter byte under one tmux guard. Each supported CLI adapter declares its command and settling behavior.
- Relay sends usual task and run prompts independently of clear. Every Fox continuation requests a full read of the project’s `FOX_SKILL.md` and current durable plan, tasks and controls. After recorded progress or delayed revision adoption, Fox can receive a wake to keep pursuing eligible work. The Fox skill prioritizes evidence review, remaining independent actions, and durable closure or a real dependency or owner decision.
- Relay removed clear-effectiveness observation and restoration receipt handling, retries, alerts and effectiveness metrics. Request-token accounting and ordinary task-delivery proof remain. Historical diagnostic records remain readable through `recovery --reset`. Old yield flag spellings are accepted for compatibility with stored requests. Automatic clearing follows the recorded-progress policy.
- Ran the supported `role_instructions.write(project)` installer under the `agentop-dev` Relay lock. The four generated files match the shipped bundle, the follow-up call was idempotent, and `PROJECT_GUIDE.md` retained SHA-256 `681e1656663de43cb30c0fc5fe873d718c0e69390f37bbac6fe77132bf6f09e8`. No live role was stopped or cleared. No push, release or service restart was performed.
- `python -m pytest -q --deselect=tests/test_track.py::test_only_the_coordinator_closes_once_no_task_is_open_and_create_loads_the_folder_again` passed **899 tests**. P7 evidence independently reproduced the deselected snapshot failure on the pre-change UI commit `7e18c06`. Coverage includes Codex and Claude terminal writes with read-only and browser clients, refusal when attachments change, draft and typing-lock protection, Fox-only targeting, completion-before-clear, continuation with no result or a failed/interrupted submission, legacy record isolation, usage totals, approved-plan adoption and Worker receipt/cleanup safeguards. The CLI findings above are separate from the automated tests.
- `python -m compileall -q src/agentop` and `git diff --check` passed. Ruff passed for Relay, Projects wake, tmux and the changed tests. Ruff's syntax and Pyflakes checks passed for the three adapters.
