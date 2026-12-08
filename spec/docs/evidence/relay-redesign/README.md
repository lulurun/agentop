# Relay redesign validation

Implementation: steps 1–5 of `docs/0_13_01_relay.md`, on `core-refactor`. These runs were made from the uncommitted tree on 2026-12-07 and 08. The running service was not restarted, and existing Relay project records were not changed.

The new role-scoped CLI uses schema 2 records, preserves report snapshots, counts open Workers from records, checks dependencies and run controls, applies the configurable push-back and decision rules, and records messages before delivery. Fox's after-turn helper rechecks Workers, holds other messages until it finishes, and keeps continuation independent of clearing. The Progress Viewer reads new records and legacy history. Both coordinator skills now describe the new interface and pursuit policy. The retired execution modules and public commands were removed.

## Checks

| Check | Result |
|---|---|
| Unit suite | 792 passed |
| Spec tooling tests | 6 passed |
| Relay UI unit tests | 29 passed |
| UI build | Passed |
| Relay browser tests | 3 passed, including a new plan and read-only historical plan |
| `relay-loop:codex` | Three consecutive passes (`resumed-1` to `3`) |
| `relay-push-back:codex` | Three consecutive passes, on an earlier build than the others |
| `relay-confirm-owner:codex` | Three consecutive passes (`terra-resumed-1` to `3`) |
| `relay-confirm-timeout:codex` | Three consecutive passes (`terra-1` to `3`) |
| `relay-parallel:codex` | **Open.** One pass of the final case (`final-1`); later runs hit Codex's usage limit or timed out |
| `relay-switch:codex` | **Open.** One pass (`terra-resumed-1`); in run 2 Fox hit the usage limit while judging the last Worker |
| `paxton-clear:codex` | **Open.** The last run hit the usage limit before starting |

All live runs came before a code review on 2026-12-08, which fixed how Relay gets out of stuck states: a service loop ended by an `OpsError`, a clear aimed at a dead Fox or left by a dead helper, a timed-out question during a close, a hanging expert, and a message whose delivery was uncertain. Unit tests cover these, but no live run has used the fixed code.

The `*-final-*.json` and `*-checked-*.json` files preserve command records from the final attempts. Fox hook events are copied beside them when available. Ignored `.log` files contain each runner's result and runtime folder. The runtime folders retain the result snapshots and transcripts after copied sign-ins have been removed.

## Earlier attempts

Earlier successes and failures remain inspectable in the other JSON records and runner logs. The first parallel checks observed a scheduled clear but ended the agents before observing it; the final case waits for a new conversation after the last signoff. One earlier loop attempt overlapped the introduction of cleanup identity pinning: its terminal Worker lacked that new pin, so cleanup was withheld and the bench removed it. Final cases also observe terminal Worker sessions stopping.

Several runs hit Codex's interactive rate-limit model-switch reminder. The host already disables that reminder; the isolated config had omitted the preference. The spec seed now disables the reminder too, while keeping the selected standard model. No live test dismissed a dialog or changed models for an agent.

The owner-answer case originally required a passing expert score even after the owner overrode the recommendation. An expert correctly scored green zero after the owner chose blue; the runtime followed blue. The assertion now requires a passing score only for the timeout path. The Paxton clear case also had an observation race: its old transcript could satisfy a plan-proposal check before the new request had been flushed. It now waits for the request and skill marker in the new conversation.

No Claude model combination was run. The section 13 proposals remain unimplemented.
