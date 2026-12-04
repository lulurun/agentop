# P7R2 M2A1 · Optional Fox context clearing

Implementation commit `b0d34b996f31e20ea7c381459b2058825fc377e8` follows accepted UI commit `7e18c06`. The `v3.3.0` tag still identifies release commit `8dd9a99`.

| Acceptance criterion | Implementation and verification |
| --- | --- |
| Continue authorized work from durable records | Removed clear and restore checks from dispatch, direct completion, acceptance, start/resume, notification delivery, and close. The default recovery head reads current revision, tasks, decisions, evidence and run state. Tests replay stale pending, skipped, failed, unknown and unrecognized context records through plan adoption, pause/resume, report delivery, acceptance and close. A twenty-action test interleaves direct completions and Worker acceptances with clear hooks absent. Parallel reports remain individually deliverable and reviewable. |
| Preserve approval and delivery safeguards | Tests keep an affected revision queued until pinned Worker cleanup is verified, enforce dependencies and approval, check report artifact fingerprints, reject new work during pause/close, and require pending reports and tasks to drain before close. A wake with uncertain submission remains non-replaying when Fox is replaced. Cleanup can still retry after inspection of the original session. |
| Save first and clear only when safe | Context remains by default. `yield --clear` can request one bounded attempt after a new completion and a durable checkpoint. Before the terminal write, the fixture verifies the completion, projected checkpoint, `NEXT.md` and saved send reservation. Tests exercise a verified clear, a failed write, missing proof, interruption after the send reservation, missing hooks, replacement, draft, permission input, owner input and pause. Cleared Fox reads the current records, and normal wakes preserve a draft while queued. Relay retains historical clear records and recorded restoration telemetry. |
| Propagate the shipped policy | Updated both role skills, the generated role selector and CLI/plugin docs. Ran the source `role_instructions.write` mechanism under the `agentop-dev` Relay lock. All four generated files match the source bundle, a second call leaves their modification times unchanged, and `PROJECT_GUIDE.md` is byte-identical. No live role was stopped or cleared. |

Verification

- Focused pytest run for Relay, role guidance, migration, tmux, wake, signals and request usage passed **153 tests**.
- Ruff on Relay source and the changed tests passed. `git diff --check` passed.
- The full suite reported **894 passed and one failure**. `tests/test_track.py::test_only_the_coordinator_closes_once_no_task_is_open_and_create_loads_the_folder_again` also fails on a clean archive of `7e18c06`, where the actual closed project contains `.project/closed.json` and the test snapshot expects no such entry.
- The broad suite excluding that confirmed baseline failure passed **894 tests**.
- Clear and recovery checks used simulated agent lifecycles and isolated tmux tests. No push, release, deployment or service restart was performed.
