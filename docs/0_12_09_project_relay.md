# Project Relay

Current Relay records govern execution. Accepting a verified Worker report or recording a direct `note --done` saves the completion, pinned criteria, evidence fingerprints and a recovery checkpoint. Fox can decide multiple reports, dispatch eligible actions and complete or close a run regardless of context-clear or restoration status. Approved-plan adoption follows the affected-work and cleanup rules. Prompt delivery follows its own session and receipt checks.

Fox accepts reviewed evidence with `task accept TASK --report REPORT --checked TEXT --request-id ID`. Acceptance and terminal failure queue Worker cleanup after Relay commits the task decision. Relay refuses the former Worker-retention flag `task accept --keep` (also `task fail --keep`). Use `task reject` when the Worker should stay available for a correction.

Cleanup verifies the terminal task, project, managed process generation and original tmux pane. A successful cleanup requires evidence that the original process exited and the tmux session is absent. Unavailable inventory, failed stops and unverifiable launches stay visible in `task show TASK`, `status` and `reconcile`. Relay retries against the saved identity. To request an immediate recheck after inspection, use `reconcile --retry CLEANUP_ID --reason TEXT`. Legacy launches without an identity pin require manual verification.

## Context clear policy

Clearing has one purpose: reducing token usage while completing a project. When it works, Fox uses fewer tokens; when it does not, Fox may use more. Either way, the project proceeds to completion with the same logic, approach and next actions. Clearing is an optional optimization and is never an execution requirement.

Automatic clearing has three requirements:

1. **Fox only.** Relay automatically clears only the registered Fox session, never Paxton or Workers.
2. **Record progress first.** Fox saves its progress, evidence and actionable next step in durable project records before any clear attempt.
3. **Restore Fox's ability afterward.** After clearing, Fox reads the project's `FOX_SKILL.md` completely, then recovers the current plan, run controls, tasks and next step from durable records before continuing.

Relay schedules the optional attempt when Fox accepts a verified report or records a direct completion. After the same Fox turn ends, Relay checks the pinned process, pane, attachments and empty prompt before submitting. A superseded or unsafe opportunity passes without a write.

Relay and its agents do not monitor, poll, verify or acknowledge whether a clear worked. There is no clear-success receipt, recognition requirement, retry, alert, escalation or automatic repair workflow. The human observes whether clearing works and instructs a fix if needed. Continuation prompts remind Fox to read `FOX_SKILL.md` and recover current records without detecting whether clearing succeeded.

Dispatch, report review and acceptance, plan adoption, prompt delivery and project completion never wait for a clear or its recognition. A missing, skipped, failed or unrecognized clear changes only token usage. Existing approval, dependency, run-control, Worker cleanup and task-delivery safeguards still apply. Safe terminal input protects owner drafts and active work before a clear attempt; it does not create a requirement to observe the result afterward.

`recovery` computes the current head from the executing revision, run controls, open work, decisions and recorded outcomes. Use `recovery --events` for paginated execution references. Historical checkpoints and clear diagnostics may remain available through `recovery --reset ID`; they are passive history and never prerequisites for progress. Read specific evidence with `plan show --revision REV --action ACTION`, `execution show --event ID`, `task show TASK` and `decision show QUESTION`.

## Operating the roles

Paxton maintains the owner-approved direction and plan; Fox executes `executing_revision`, which can lag `approved_revision` while `queued_revision` awaits safe adoption. Preserve existing IDs in revised/appended drafts; omit `id` on new entries, optionally using `key` names for dependencies. Relay allocates IDs and returns their mapping. A direction change starts a new generation.

For mutation commands accepting `--request-id`, use a distinct ID per operation and recover the same operation with the same ID and identical payload. Command commitment does not prove prompt delivery: inspect delivery receipts separately. Never substitute a new ID to replay uncertain effects. Inspect the intended session and transcript before retrying an ordinary prompt through the supported command.

Fox checks each report against every criterion and uses the exact pending report ID for acceptance/rejection. Reject with the specific missing criterion and correction needed. Three total rounds include the initial report; after exhaustion, fail and ask Paxton to replan or raise a decision instead of cycling new Workers to evade budgets. Sequence edits to a shared checkout. The exhausted-rounds error suggests the project owner's command namespace: Relay task IDs and request IDs for Relay, Coordinator session names for Projects.

Every Fox yield needs revision, an actionable next step and request ID. `waiting` requires pending work, a revision transition, pause/close or an owner decision. Decide outstanding reports first. `owner` additionally needs question/recommend/default, optionally action scope and meanwhile work. Paxton reads and answers the decision through Relay after obtaining the owner's response. `blocked` needs need/tried and makes a running run blocked; an answer alone does not resume it. Normal `done` needs evidence, drained tasks, closed milestones, a fresh review and resolved transitions/decisions. The packaged Fox skill provides the compact command reference.

Owner-requested close takes priority: Paxton records `run close` with executing revision (or approved revision if none executes), reason and request ID, then inspects closed versus closing state. In closing, Fox drains tasks by accepting or failing rather than rejecting or starting new work. After drain, `yield done` closes without unrelated milestone/review requirements. Pause prevents new dispatch and preserves in-flight work. Paxton starts/resumes the latest approved revision when owner-authorized and a pause/blocker is resolved. Fox reviews reports, records their outcomes and selects the next eligible action from the executing revision. It keeps pursuing independent work until the objective is complete or progress needs a real dependency or owner authority. Relay can wake an idle Fox after recorded progress or delayed revision adoption. Every Fox prompt tells it to read `FOX_SKILL.md` completely and recover current records. Paxton continues useful planning work within the owner's direction.

## Persistent Paxton and Fox roles

Each Relay project has four generated guidance files: `AGENTS.md`, `CLAUDE.md`, `PAXTON_SKILL.md` and `FOX_SKILL.md`. Agents must not edit them; this is an instruction contract, not filesystem permission enforcement. `AGENTS.md` contains the complete current role skills in conditional sections. `CLAUDE.md` imports it. References in the generated files are relative to the project root, so copying a project to another machine does not bind the guidance to an old path.

`PROJECT_GUIDE.md` is the editable project memory. Paxton and Fox read it at initialization, reopening, after `/clear` or compaction, and before acting on a new request. They maintain concise durable project rules, preferences and working habits there. Paxton also writes project-specific notes and memos, owner corrections, useful findings and reminders worth keeping there as learned and before context resets. It consolidates existing entries, distinguishes verified facts from open questions, and avoids scattered standalone memory files or transient thoughts and logs. Approvals, plans, task evidence and run controls remain in Relay records and their required artifacts, with guide references when useful; the guide is not a replacement for them. Back up this file with the project. If it is missing during an installation check, agentop creates an empty guide template; it cannot recover lost project memory.

Initialization, explicit role recovery/reopening and plugin/service startup check `.project/relay-instructions.json`. Its portable manifest records the SHA-256 of the packaged four-file guidance bundle, not a release version or machine path. A new project, legacy project without a manifest, or changed shipped template bundle installs the guidance once. Releases with unchanged templates do not rewrite it. The two-second reconciliation loop never installs guidance. With the same template fingerprint, even edited or missing generated files are left alone: restore them from a backup or a matching agentop installation, rather than expecting a runtime repair. Editing these files does not change the installed template fingerprint.

On first migration or a shipped template upgrade, agentop preserves text outside the old managed blocks in `AGENTS.md` and `CLAUDE.md` by appending it to the existing guide before replacing the generated files. It labels the source and keeps legacy Claude Code instructions explicitly scoped to Claude Code. Existing guide text is preserved; import-only `CLAUDE.md` remains import-only. The manifest is written last, and retrying an interrupted installation does not append the same complete, source-labelled preservation section again. A source/content hash identifies each section; matching ordinary guide text or substrings never suppresses preservation of the original scoped instructions. Unreadable manifests or malformed instruction markers stop installation without overwriting the affected guidance. Existing Relay projects receive this migration on service startup without starting, prompting or clearing a session. Migrated Projects use the same mechanism alongside their preserved legacy context.

Before every request, including startup, reopening, `/clear`, and compaction, the agent reads the selector and runs `agentop project-relay status --json`. Its `current_role` identifies the exact registered Paxton or Fox session; a Worker, external caller or unrelated session gets `null`, even if it has the same display name. Only the matching conditional role section applies. Paxton reloads `PAXTON_SKILL.md`, the guide, durable direction/plan, private draft, run state and inbox. Fox reloads `FOX_SKILL.md`, the guide, approved plan, tasks and recovery head. The full conditional skill bodies remain in persistent project instructions when a tool reloads them after `/clear` or compaction, so recovery does not depend on an earlier prompt or a pointer alone. This supplies the guidance but cannot certify that a model actually read a file or followed it.

New and resumed role processes receive the skill body in their orientation prompt. Reopening a still-running Paxton queues one skill-bearing recovery prompt pinned to that session, using the normal draft/busy guards and transcript receipt checks. Reconciliation never blindly repeats an uncertain submission. Reopening a stopped Paxton uses its normal startup/resume orientation once. Reopening stays idle and does not start Fox; an uncertain Fox boundary is preserved and does not block Paxton's recovery prompt. Fox uses current Relay records on its next turn.

## Fox token metrics

```sh
agentop project-relay metrics --project NAME
agentop project-relay metrics --project NAME --revision P1R2 --action M4A2 --json
```

Token metrics report Fox's recorded usage for completed actions. Historical clear diagnostics are available through `recovery --reset ID`.

**Measured usage.** Codex reports cumulative input including cache reads and writes. Relay differences successive counters and subtracts explicit cache reads and writes to derive uncached input when both are present. It checks available last-request counters against the differences, ignores duplicate counters, and rebases on decreases without counting the crossing sample. A fresh stream's first counters require matching last-request counters before they count. A cumulative difference without corroborating request input is eligible as interval usage only when both counter timestamps fall inside the measurement window. Claude reports uncached input, cache read and cache creation separately. Relay combines those three for total request input when all are measured and counts one assistant message ID once, preserving the latest observed fields across streamed copies.

Only Fox's primary transcript contributes. Available provider samples are attributed to action usage without counting a sample more than once. A provider-reported zero is measured; a field with no observations is `null` in JSON and “unavailable” in text. Missing transcript data does not affect project execution.

Token observations follow the local transcript format and can omit reasoning, internal retries or provider-side work. Cache writes and reads have different economics, and billing and quota can use provider accounting outside the transcript. Usage observations do not establish actual token, billing or quota savings from clearing. The human judges whether the optimization works.

## Human input

Talk to Paxton for new requests. Fox starts with its input bar locked; use its explicit unlock switch only when direct input is needed, and relock it afterwards. Workers always remain locked. These UI guards do not interrupt Relay task delivery, reports, or recovery. Existing role and Worker records receive the policy when the service starts or reconciles Relay.

## Reopening a project

The New project page lists closed Project Relay projects with a Reopen button. Reopen uses the saved Paxton and Fox tool/model selections and resumes Paxton when possible. The run returns to idle; Fox and execution start only through the existing approved-run controls. Files, plans, task records, conversations and uncertain Fox boundaries are preserved. Pending messages from the closed run are superseded. The closed marker records the reopening.

### Migrating closed Projects

Project Relay's New project page also lists closed projects owned by the legacy Projects feature. Choose Paxton and Fox tools/models above the list, then use **Convert and reopen**. This works with the Projects plugin disabled. Migration converts the existing folder to Project Relay, opens Paxton and leaves execution idle until a plan is approved and started.

Source trees, notes, results, task records and session history stay in place. Original project metadata, AGENTS.md, CLAUDE.md, the Coordinator skill and the saved layout are preserved under `.project/legacy-projects/`. The active instructions switch to Relay and point to the preserved requirements; the saved Coordinator and Progress tabs switch to Relay. The first Relay plan uses the generation after the last legacy direction, leaving the old plan files intact. Running legacy sessions and unresolved legacy tasks must be stopped/resolved before migration. Invalid tool/model selections leave the project closed. A failed Paxton start leaves a converted project that can be recovered by retrying with the same selections.
