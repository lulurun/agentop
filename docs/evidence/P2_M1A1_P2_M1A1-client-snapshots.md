# P2R1 M1A1 frontend session snapshots

Project Relay task `P2_M1A1-1`, round 1. Implementation `c72bbb5bb0c3d4a9ac8afd04f5d65ade2c2ad3d0` on `relay/p2-client-sdk`, based on `40077ef`. Reviewed the repository guidance, design index, full frontend SDK design and the approved action from `agentop project-relay plan show --revision P2R1 --action M1A1`.

## Acceptance evidence

| Criterion | Implementation and verification |
| --- | --- |
| Versioned, typed host and session reads | The frontend exposes frozen `window.agentop` with `apiVersion: 1`, `getHosts()` and `getSessions(host)`. Trusted app modules can also import the same instance from the store. Stable IDs take precedence over exact service names or UI aliases. Ambiguous names include candidate connection IDs. Session refs contain the connection ID and session ID. The tests exercise two services with the same session ID, an alias rename and duplicate aliases. |
| Pure, sanitized reads from UI state | The store publishes the selected host's session map to the existing UI fields. The SDK reads the per-connection maps directly and projects the managed rows shown by the UI across their groups. It returns frozen DTOs, arrays and snapshots. The tests assert the exact fields and verify zero fetches, socket constructions, refreshes, scheduled tasks, storage reads or store notifications from getter calls. Unmanaged process-scan rows, URLs, tokens, terminal attachments, working directories and raw clients are excluded from the DTOs. |
| Normal connection lifecycle | Each opened host owns its event socket, reconnect timer and event batch. A saved host is `disconnected` until selected by the UI. A connected stream starts `not_loaded` and becomes `ready` with its first full snapshot, including an empty result. A dropped stream retains its last snapshot as `stale` and requires a new full snapshot before accepting deltas. Sign-out, revocation and forgetting discard the relevant session map. Tests cover a late ticket, inactive host updates, an old socket frame, deltas before resynchronization, renewal and sign-out. |
| Pinned request context | The internal request context validates the original source client and freezes both host/session refs. It rechecks the exact client objects, ready snapshots and session identities before use. Tests cover a wrong source client, switching views, changing the alias mapping, reusing an ID on two hosts and replacing the signed-in client. Local UI actions also pin their initiating connection so late auth and history responses affect the right host. |
| Plugin-free core and compatibility | The SDK module has no imports. The store tests run the UI lifecycle with an empty feature registry and empty server plugin list. The browser switching test reads both hosts through the shipped SDK while exercising the existing terminals. Project and Relay layouts, login and token renewal use their existing UI. M1A1 delivers the snapshot and request-context foundation. Terminal input primitives, source-agent request transport and plugin extension loading belong to later actions. |

## Verification commands

Executed in `ui/` with the locked npm dependencies. Chromium uses Playwright's matching build. Browser fixtures use temporary service state and private tmux sockets.

```sh
npm ci --no-audit --no-fund
npm test
npx tsc --noEmit
npm run build -- --outDir /tmp/agentop-p2-m1a1-web-review
AGENTOP_E2E_WEB_DIR=/tmp/agentop-p2-m1a1-web-review npm run e2e -- \
  remote.spec.ts login.spec.ts app.spec.ts projects.spec.ts relay.spec.ts tabs.spec.ts views.spec.ts \
  control.spec.ts remote-bridge.spec.ts --fully-parallel --workers 8 --output /tmp/agentop-p2-m1a1-e2e-review
```

- Vitest passed 275 tests in 27 files, including four SDK and UI lifecycle tests. jsdom emitted its canvas advisory.
- Standalone TypeScript checking and the production build passed. Vite emitted its chunk-size advisory.
- Playwright passed all 82 selected Chromium tests, including the two-host SDK and terminal test, auth renewal followed by a service restart, Sessions, project and Relay layouts, client login, and the existing Remote Bridge regression test.
- Browser test changes use exact accessible roles for the start and settings controls and wait for Progress Viewer records after refresh. Earlier runs exposed ambiguity in those locators and an assertion before the records finished rendering.
- `git diff --check` passed. Validation used Linux Chromium and test services. Native Tauri behavior was outside this run.

The project copy is `track/P2_M1A1_P2_M1A1-client-snapshots.md`. Independent review belongs to Fox.
