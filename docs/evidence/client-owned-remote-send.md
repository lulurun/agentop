# Client-owned Remote Send verification

Implementation branch: `relay/p2-client-sdk`, following `ce0eec4` (shared tmux-session registry) and `79f5877` (Remote Bridge removal). No deployment or release is part of this work.

## Architecture

- Core SDK owns pure UI-backed getters, the generic tmux registry and shared terminal input. Visible and background input share the same authenticated PTY socket, submission ordering, draft/selection/copy guards and acknowledgements.
- `remote-send/client.ts` is an app-built lazy module. Initially disabled means no implementation chunk request or operation. Source connection toggles register/dispose operations and cancel pending work; saved functions cannot bypass disablement.
- `agentop remote` reads source text/stdin/files and emits a generic method envelope. The existing per-command source-service sign-in supplies a short-lived ordinary client token. No destination credential, connection registry or Linux peer adapter is introduced.
- The generic authenticated loopback API forwards to one exact local source attachment. Source creation identity, authenticated client instance, timestamped IDs, persistent replay reservations, bounded frames and conservative receipts prevent redirect/replay. It never resolves or delivers to a destination.
- Destination discovery is entirely in the scoped frontend registry; terminal input uses tickets and ordinary WebSockets. The old `remote-bridge`, Unix ingress, prompt-target, submit-prompt and server remote execution paths remain absent. The unused peer helper is removed too.
- API v2 revision 2 advertises the generic control/input additions. SDK API version remains 1; its existing getters remain compatible. New services/clients are required for acknowledged Remote Send; older services still support normal manual terminals.

## Local evidence

Linux, Python 3.13.9, Node 22.21.0, tmux 3.7c, locked UI dependencies and matching Playwright Chromium. Test services use private state, ports and tmux sockets; fake agent binaries never contact a real model.

- Full Vitest suite: 259 tests in 28 files passed. TypeScript checking and production build passed. Expected jsdom canvas and Vite chunk-size advisories remain.
- Backend CLI/host/plugin/source-channel regression group: 154 tests passed. The subsequent API revision/transport/native source group passed 128 tests. Actual native CLI subprocesses exercise core reads and binary file envelopes through captured stdout and authenticated control sockets.
- Live service, Dialogues and client-call group: 90 tests passed after cancellation-safe socket cleanup was added. Relay's 45 backend tests passed serially. One earlier parallel Relay cleanup assertion failed and passed in isolation and in the full serial Relay run; its implementation was not changed.
- Browser regression group: 49 cases passed initially; the remaining Input Reception fixture expected the obsolete off-by-default state. Its assertion now matches the existing on-by-default implementation and verifies both toggles; the corrected case passed.
- Six targeted browser cases passed: source CLI delivery, Projects' scoped Coordinator registration, Relay's scoped Paxton registration and disablement, live read-only Dialogue agents, History exclusion, and feature switching with connected terminals.
- The source delivery browser case observes exact multiline Unicode/metacharacter bytes at a background destination with a duplicate name on the source host. It also checks binary metadata, saved draft rejection, competing clients, duplicate request IDs, lazy chunk loading, plugin disablement, zero lookup discovery GETs and absence of server delivery APIs.
- Dropping the actual Enter acknowledgement yields exit 2/unknown after exactly one observed destination submission. No replay follows; a subsequent SDK send is blocked for inspection.
- Skill validation passes using the skill-creator validator. `git diff --check` passes.

## Native CI

`.github/workflows/client-send.yml` runs native Linux/macOS source CLI, core/control transport, file and live PTY cases, plus Linux frontend/build/browser checks. The first run on `e3624bd` is [47046995938](https://github.com/lulurun/agentop/actions/runs/47046995938): Linux native passed; macOS exposed a shell-script process-name assumption in the fake-agent fixture, and the Linux browser job exposed a redraw defect on a retained terminal. The fixture now recognizes the actual interpreter/script argv without mocking a platform; native CI uses two workers to avoid overloading the macOS runner. Newly mounted views request a redraw on the same tmux client instead of replaying old terminal capability queries. The follow-up run on `b440d32` passed Linux native and all 50 browser cases. Its Mac job passed 77 cases; the remaining Linux-only `/proc/self/fd` assertion was replaced by `psutil.Process.num_fds()` in `abc40d6`, preserving the leak test and its thresholds.

The final run on **`abc40d6f71163d7e83d97faeba281fa73369c7d6`** is [47065460734](https://github.com/lulurun/agentop/actions/runs/47065460734), with all three jobs successful:

| Runner | Native tools | Result |
|---|---|---|
| Ubuntu 26.04 | Python 3.13.18, tmux 3.6a | 78 native tests passed |
| macOS 26 ARM64 | Python 3.13.17, tmux 3.8 | 78 native tests passed |
| Ubuntu browser | Node 22.23.5, locked npm dependencies, Playwright Chromium | 259 unit tests, TypeScript/build and 50 browser tests passed |

Both native jobs ran real source CLI subprocesses with captured stdout, core routing, binary-file envelopes and the live terminal/cleanup suite. There were no skipped peer-credential cases standing in for native support. The actual destination keyboard-delivery proof is the Linux browser test; native Tauri UI behavior was not separately exercised. Mac support is not inferred from platform mocks or skipped peer-credential tests.

## Usage and activation

See [Remote Send](../0_12_10_remote-send.md) for exact CLI/JS examples, limits, clocks, TLS, receipts and migration. Enable only the new `remote-send` plugin on the source connection after reviewing/deploying this candidate. No automatic live activation is performed here.
