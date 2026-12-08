# P1R2 M4A3 independent validation

Worker `P1_M4A3-1`, round 1. Reviewed the executing P1R2 plan and M4A3 criteria in the project Relay record and track, plus the repository instructions and accepted reset and telemetry commits `26c016a` and `0059542`. Validation changes are in `6f898492b2da1a48793b8dfdf9892fbf647e46e7` on `relay/p1-m1a1-bridge`, in `/home/lulurun/.agentop/projects/agentop-dev/code/agentop-bridge`. This report and the JSON evidence are in the following branch commit. Shared `main` was clean at `5c3eb04`. The accepted remote bridge, delivery, file and skill commits `53e50a0`, `74509a8`, `9435e84` and `fe4a554` are branch ancestors.

## Lifecycle and accounting findings

- The isolated CLI harness ran a 20-action plan for Codex and a separate 20-action plan for Claude, alternating direct evidence notes with accepted Worker reports. It rejects and corrects the same Worker action and replays completion requests. Each plan recorded 20 unique completion, checkpoint and reset identities, 20 linked conversation rollovers and one clear and one restoration per boundary. The fixture checks the durable checkpoint before terminal mutation and verifies the ordered Stop, clear, SessionStart, clear verification, restore reservation and receipt. Each recovery packet was 1,982–2,054 bytes, with the current rationale, criteria reference, artifact SHA-256, revisions, concerns and next action. The packets excluded earlier rationales. The unsupported-tool fixture used two simulated boundaries to exercise unavailable telemetry.
- Targeted regressions cover two pending Workers, failure/reassignment and correction before clear, pause/resume with queued decisions and a revision, closing and final completion, drafts before clear and before restoration, replacement and plugin disable, late or missing acknowledgements, and replay after a crash between submission and receipt persistence. Codex can acquire its new conversation ID at the first restoration prompt. Reconciliation checks receipts without mutating the terminal again. A private tmux test separately verifies literal `/clear` plus Enter and copy-mode refusal.
- Two accounting regressions failed against accepted code and passed with the review fixes. A Codex cumulative interval crossing the recovery window start could mask the same interval's valid observation in a wider action window. Attribution now prefers usable evidence and counts the interval once, even under an action filter. Claude assistant rows with no observed counters now count as unavailable samples. Explicit zero and partially present counters remain distinguishable. Provider tests also exercise Codex duplicate and inherited totals, rebasing after a decrease, Claude streamed IDs and sidechain exclusion, cache field semantics, recovery overlap, session rollover, model identity and missing fields.

## Fixture measurements

Codex and Claude fixture values were deliberately matched to verify accounting across formats. Each provider produced 50,840 measured input and 952 output tokens from 58 request samples. Included in that total were 9,840 recovery input and 342 recovery output tokens across 38 requests. The input breakdown was 40,382 uncached, 10,168 cache read and 290 cache write. Each provider had 20 pre-clear inputs and 19 first post-restore inputs. Action 3 had a verified recovery receipt but no recovery usage sample. Both unsupported-tool cycles had null token counts and zero coverage.

For M1A2 the observed request inputs were 1,200 before clear and 120 at the first recovery request, a difference of 1,080. Two recovery requests used 340 input tokens and 18 output tokens. The documented counterfactual holds pre-clear input constant at 1,200 for one hypothetical no-clear request and subtracts 340 for an estimate of 860. Per supported provider, 19 eligible windows sum to 39,700 hypothetical input minus 9,840 measured recovery input, yielding 29,860 potential input tokens. The horizon ends with the recovery turn. The model assumes the same model and continuation point, retained history, no compaction or truncation, and zero incremental next-step input. Recovery costs include all observable requests in that turn. The estimate is a fixture-based counterfactual. It provides no comparative performance, billing or quota evidence.

## Commands and durable evidence

Run from the isolated worktree with Python 3.13.9, Node 22.21.0 and the locked UI dependencies.

```sh
RELAY_VALIDATION_OUTPUT=/tmp/m4a3-evidence-final python -m pytest -q -n 0 tests/test_project_relay.py -k twenty_compact
python -m pytest -q tests/test_project_relay.py tests/test_request_usage.py tests/test_signals.py tests/test_tmux.py tests/test_wake.py tests/test_history_stats.py tests/test_claude_meta.py tests/test_remote_bridge.py tests/test_remote_file.py tests/test_prompt_delivery.py tests/test_plugins.py tests/test_plugin_cli.py tests/test_host.py
python -m pytest -q
git diff --check
```

The harness passed all three configurations. The focused backend run passed 226 tests. The unfiltered backend run passed 845 tests and failed one OpenAPI snapshot check. Running `python -m pytest -q -n 0 tests/test_service_units.py::test_generated_api_schema_is_current` from a fresh `git archive 0059542` reproduced the single difference in `info.version`, committed as `2.15.0` and generated as `2.17.0`.

```sh
# From ui/
npm test
npx --no-install tsc --noEmit
npm run build -- --outDir /tmp/m4a3-vite-dist
PLAYWRIGHT_BROWSERS_PATH=/tmp/m4a3-browsers npx --no-install playwright install chromium --only-shell
# In a temporary detached worktree at 6f89849, from ui/ with its own matching webdist
npm run build
PLAYWRIGHT_BROWSERS_PATH=/tmp/m4a3-browsers AGENTOP_E2E_PYTHON="$(pyenv which python)" npm run e2e -- --output /tmp/m4a3-playwright-matched
```

UI unit tests passed 270 of 270. The type check and production build passed. The matched-build browser run passed 89 of 93 tests. All four failures reproduced on the accepted baseline. The browser suite ran with temporary services, fake agents and private tmux servers. The first run used the external-build override. Its phone header failure came from the page serving the new bundle while the version endpoint read the worktree's existing bundle, so the page showed a reload badge. The matched-build run passed the phone header test. Both Relay browser tests and all five remote browser tests passed.

An untouched detached worktree at `0059542` reproduced the following unrelated browser failures with its own matching build. The Progress Viewer assertion read an empty action list immediately after Refresh. Reception expected the toggle off and saw it on. The dialogue and settings tests matched multiple elements for their “Agent” and “Close” locators. To reproduce the baseline checks after `npm run build` from that worktree's `ui/`, use the same browser and Python environment and run

```sh
npm run e2e -- --workers 2 --output /tmp/m4a3-playwright-baseline-matched -g 'on a phone the header fits|reception holds a prompt that looks like new work|a session in a dialogue is labelled|settings change the theme'
npm run e2e -- --workers 1 --output /tmp/m4a3-playwright-baseline-progress -g 'Progress Viewer groups each action'
```

The backend and UI checks exercised verified source ingress, exclusive client claim and receipt, reconnect and replay, disconnect and plugin disable, transport downgrade and redirect rejection, exact saved alias and session/project routing, client-held credentials, no automatic retry after uncertain delivery, safe prompt submission, file bounds and binary round trip, and shipped-skill discovery. The browser remote checks additionally exercised local connection switching and the reverse proxy. M3A2 still owns the full two-service plugin path from source CLI through the bound client into destination tmux, including Coordinator routing and binary round trip.

The evidence files under `docs/evidence/P1R2-M4A3/` are `codex.json`, `claude.json` and `antigravity.json`. Each contains every boundary's IDs, timing, proof, evidence digest, packet size, measured inputs and estimate, plus the aggregate and actual filtered CLI output in JSON and text. Re-running the harness reproduces counts and arithmetic, with fresh timestamps and fixture session and event IDs.

```sh
[Retired Relay command example omitted; exact historical syntax is preserved in git.]
[Retired Relay command example omitted; exact historical syntax is preserved in git.]
[Retired Relay command example omitted; exact historical syntax is preserved in git.]
```

The harness invokes these CLI paths against temporary fixture state. JSON schema version 1 includes `project`, `measured_usage`, `recovery_usage`, `resets`, `context_coverage`, `potential_no_clear_estimate` and `cycles`. Cycle records include completion/checkpoint/reset IDs, Fox process context via the session and provider, old and new conversation IDs, timestamps and proof, action and recovery windows and token coverage, paired context samples, the estimate and its exclusion reason. A field with no observation is `null`. The filtered Codex text reports “Observed request input: 1,200 pre-clear, 120 first post-restore, 1,080 difference” and “Potential no-clear input-token reduction (estimate): 860”.

Runtime changes are confined to `src/agentop/plugins/project-relay/metrics.py` and `src/agentop/agentclis/claude.py`. Tests changed in `tests/test_project_relay.py` and `tests/test_request_usage.py`, with attribution documented in `docs/0_12_09_project_relay.md`.

## Limits and operating status

The harness uses synthetic terminal state and provider-shaped local JSONL fixtures. Tests verify Relay's decisions and durability under those inputs. Real agent versions may emit different hooks or late transcript rows. Coverage reflects the transcript fields and windows Relay could attribute, and the unsupported-tool simulation verifies null handling only. Live owner-session validation and production deployment remain separate. No live `/clear`, service restart, deployment or remote destination send occurred during validation.
