# P1R2 M3A2 remote bridge validation

Worker `P1_M3A2-1`, round 1. Reviewed the executing P1R2 plan and its four M3A2 acceptance criteria, the branch instructions, the accepted bridge and remote-send changes, and the M4A3 regression baseline.

The validation worktree is `/home/lulurun/.agentop/projects/agentop-dev/code/agentop-bridge`, branch `relay/p1-m1a1-bridge`. Its base before Relay branch work was `5c3eb04c1dc2b031b11330ef0a58cc785e3d38b0`, also the clean shared `main` checkout. M3A2 started at `8cb26f2`.

| Commit | Change |
| --- | --- |
| `53e50a0` | Client-bound bridge, terminal attachment and local ingress |
| `74509a8` | Remote CLI and client-side destination delivery |
| `9435e84` | Source file content and binary envelope |
| `fe4a554` | Shipped remote-send skill and usage |
| `26c016a` | Durable Fox action-boundary context reset and recovery |
| `0059542` | Fox metrics and counterfactual estimates |
| `6f89849` | Independent M4 boundary and accounting validation and fixes |
| `8cb26f2` | M4A3 validation evidence |
| `a2e5229` | Bound source bridge HTTP JSON and keep validation input out of errors |
| `7c22c8e` | Persist one-shot destination reservations for transport replay protection |
| `99349ee` | Connected Chromium/tmux harness and plaintext attachment regression |

This report and `chromium.json` are in the evidence commit following the harness. The assigned Relay artifact is a copy of this report. The M3A2 runtime files are `src/agentop/plugins/remote-bridge/__init__.py`, `src/agentop/service/api/{transport,prompt_delivery}.py`, and `ui/src/plugins/remote-bridge/{background,delivery}.ts`. Tests and fixtures changed in `tests/{test_remote_bridge,test_prompt_delivery}.py`, `ui/src/plugins/remote-bridge/delivery.test.ts`, and `ui/e2e/{remote-bridge.spec.ts,remote.spec.ts,proxy.ts,service.ts}`. The operating contract is in `docs/0_12_10_remote-bridge.md`. `git diff --name-status 5c3eb04..HEAD` lists the complete branch inventory, including the accepted M1–M4 changes. `git diff --name-status 8cb26f2..HEAD` isolates the M3A2 inventory.

## Connected proof

Playwright runs two real `python -m agentop.cli serve` processes from this worktree, each with a temporary service and tool home, private tmux socket, loopback API port, authenticated clients, and fake Claude/Codex executables. Two local TLS proxies use a generated CA and a hostname-validated leaf, mapping fixture DNS names to loopback only in the test browser. Chromium's temporary NSS store trusts that CA. The harness also launches Chromium with an independent trust store to test the rejection path.

The browser opens the real terminal UI on A for the managed source X, receives its scoped attachment offer over WSS, and binds the production browser worker. The browser adds B via Connect to a service under the alias `Desk` and switches to it. Each source command runs the actual `agentop remote` CLI in a new window of X's existing private tmux session. The service checks Unix peer credentials and pane ancestry. The background client claims the request from A, resolves B from its saved connections, authenticates to B with the existing client bearer, obtains dispatch permission from A, and calls B's real prompt endpoint. B's fake agent records its raw terminal input including bracketed-paste markers and Enter. The test reads destination terminal records via the fixture filesystem independently of the browser receipt.

- `remote list` returned saved aliases and exact destination inventory. `default/target-y` selected one writable session despite a same-name target in `work`. The unqualified name and a duplicated saved alias were refused.
- The 63-byte Unicode stdin preserved CRLF, a tab, shell metacharacters and the trailing LF byte for byte, enclosed in one bracketed paste with exactly one final Enter. `--project work` reached its existing Coordinator. `--project relay-fixture` reached its recorded ready Paxton. Each marker was seen exactly once in the intended terminal. The identically named decoy received no submission.
- `--file` read 1,024 bytes on A with every byte value repeated four times. The actual tmux paste contained the escaped basename, exact byte count and SHA-256. Decoding the terminal's base64 yielded the original bytes and digest `785b0751fc2c53dc14a4ce3d800e69ef9ce1009eb327ccf458afe09c242c26c9`. Destination submission bodies omitted the source path.
- Real browser cases exercised an unmanaged destination, a destination renamed after resolution, a one-second credential expired at B and retained as an expired saved entry, and revocation of the signed-in B client. A stale or ineligible target received no terminal bytes. The browser made no request with the expired saved credential.
- In the initial lost-response run the proxy dropped response headers and Chromium transparently repeated the POST, producing five copies from one JavaScript fetch. After the fix, B's SQLite reservation committed before terminal typing, and the same fault returned `unknown/dispatch_unconfirmed` after one real terminal submission. The recorded rerun shows upstream statuses 200, 409, 409 for one JavaScript fetch. The backend concurrency regression also requires one submission and HTTP 409 on a duplicate. For a lost source grant, the fault injection forwarded one grant and its duplicate over A's private loopback API, confirmed HTTP 409 on the duplicate, then discarded the granted response to the browser. The CLI returned `unknown/request_timed_out` and B received zero submissions for that request. The worker called fetch once per granted submission.

The Playwright attachment records structured CLI receipts, byte counts and negative-control results without persisting tokens, capability values, TLS private keys or raw terminal contents. The random IDs are fixture values. Two separate Python processes using the same temporary state directory verified the committed reservation. The second process received HTTP 409 from the production reservation helper. The harness exercises concurrent HTTP requests and token renewal. A full service restart during a network retry remains unverified.

## Security review

| Boundary | Verified behavior and scope |
| --- | --- |
| Cross-client isolation | The attachment proof is scoped to session and authenticated client ID, consumed once, and required for one exclusive lease. HTTP actions require the matching signed-in client and random lease capability. The browser case rejects another signed-in client holding the capability with HTTP 403. The backend tests cover competing attaches, wrong proof/client/capability, concurrent claims, and cross-client dispatch/receipt refusal. |
| Source session identity | Linux `SO_PEERCRED` checks peer UID and PID. The service resolves the peer's real process ancestry to one live pane in its configured tmux server and requires one unambiguous managed writable source row. A process outside X with X's real `TMUX_PANE` in its environment was refused. Same-UID users and code with control of the source pane are in the trusted boundary. |
| Credential confinement | The browser signs in independently at A and B. The measured source bridge traffic carried A's client token and its capability. B prompt requests used the saved B client bearer on the configured B origin. A traffic contained neither the B client tokens nor the B service token. Browser unit tests cover an origin change after selection, rejection of expired/bad credentials, and absence of reauthentication in delivery. The normal Agentop client token still has the service's ordinary privileges. |
| TLS, downgrade and redirects | Chromium completed A's terminal handshake over WSS and B's API calls over HTTPS with normal certificate verification. It rejected an unknown issuer and a certificate hostname mismatch. A real B TLS proxy returned HTTP 307 to an HTTP URL during bridge discovery. Fetch rejected the redirect before requesting the HTTP endpoint. The plaintext LAN browser regression verified that ordinary terminal WS can open without requesting a bridge attachment, even with the plugin enabled. Unit/backend policy checks deny remote HTTP and bridge WS, allow loopback, and validate host and peer on the server's loopback exception. A TLS-terminating proxy must be trusted to supply the transport scheme and protect its upstream link. |
| Terminal input and stale destinations | CLI, client and destination validation reject unsafe terminal controls, including ESC and an embedded paste terminator. Legitimate content is sent by byte-oriented tmux buffer and bracketed paste, followed by Enter. Destination rechecks project route, name, PID, session creation time and writable state inside the typing lock, and checks live foreground process and pane identity before paste and Enter. The tests observe literal shell syntax, stale changes, non-bracketed panes and departed agents. Application-level prompt semantics remain those of the destination agent. |
| Replay and duplicates | A assigns a fresh request ID at Unix ingress, permits only one outstanding request per source, grants dispatch once, and consumes receipts. Backend regressions cover old ingress IDs, duplicate grants/receipts, reconnect and old capabilities. The browser tests cover both lost grant and lost destination response. The client passes A's ID in B's keyed endpoint, and no unkeyed prompt route remains. B stores client ID, request ID and expiry before terminal input. An atomic, durable reservation rejects repeats across concurrent HTTP connections, token renewal and service restarts within the five-minute window. The store fails closed at 4,096 unexpired reservations or on a storage failure. A fresh CLI invocation is a fresh request. After the retention window or with a distinct authorized client, the reservation is outside scope. |
| Payload and JSON sizes | The source caps prompts at 100,000 Unicode code points, regular-file reads and wire frames at 512 KiB, and checks serialized overhead and encoding expansion before dispatch. B streams and caps submission body bytes before parsing. During review, source bridge endpoints were found to let FastAPI buffer JSON before applying model constraints and could expose invalid proof/capability inputs in validation diagnostics. The fix applies auth and the plugin/transport gates before a streamed 512 KiB cap on all six endpoints, returns HTTP 413 for excess bytes and emits a generic HTTP 422. Tests cover streamed overflow without relying on Content-Length, unauthenticated refusal, control bytes, malformed UTF-8, escaped JSON overhead and base64 expansion. Destination API inventory responses are parsed by the client before it applies count and source receipt limits. |
| Timeout and disconnect | Leases last 15 seconds without renewal. Requests expire after 30 seconds even while lease heartbeats succeed. Tests cover queued and claimed timeout as failed, dispatching timeout as unknown, disappearance of the active client, and explicit release/disconnect. The source CLI also conservatively reports an unknown result if its Unix connection is lost after submission. The real browser loss cases distinguish no terminal mutation from one mutation with an unconfirmed receipt. An in-flight destination API call can finish after the client loses contact. |
| Disable cleanup | Disabling the plugin removes the Unix socket, disables its HTTP routes and blocks new CLI calls. The private lock file may remain. Backend tests cover disable in the claimed and dispatching phases, and rejection of stale leases after re-enable. Disabling leaves existing agent sessions running. |

## Reproduce

Use Linux with tmux, Python 3.13 or newer, Node 22, the locked UI dependencies, Chromium, OpenSSL and NSS `certutil` (usually `libnss3-tools`). The checked run used Python 3.13.9 and Node 22.21.0.

```sh
# From the worktree
python -m pytest -q -n 0 tests/test_remote_bridge.py tests/test_remote_file.py tests/test_prompt_delivery.py
python -m pytest -q
git diff --check

cd ui
npm ci
npm test
./node_modules/.bin/tsc --noEmit
npm run build
npx --no-install playwright install chromium --only-shell
export AGENTOP_E2E_PYTHON="$(python -c 'import sys; print(sys.executable)')"
PLAYWRIGHT_JSON_OUTPUT_FILE=/tmp/agentop-p1r2-m3a2.json \
  npm run e2e -- remote-bridge.spec.ts remote.spec.ts relay.spec.ts \
  --workers 2 --reporter=list,json --output /tmp/agentop-p1r2-m3a2
npm run e2e -- --output /tmp/agentop-p1r2-all
```

The JSON report stores the `bridge-evidence` attachment as base64. To extract it after a passing run:

```sh
jq -r '.. | objects | select(.name? == "bridge-evidence") | .body' /tmp/agentop-p1r2-m3a2.json | base64 -d
```

## Check results

- Backend focused tests passed 51 of 51. The full backend run passed 856 tests and failed `test_generated_api_schema_is_current`. The only diff is committed `info.version` `2.15.0` versus rendered `2.17.0`. The exact test failed in the detached accepted baseline at `0059542` with the same diff. An early SQLite capacity test wrote its synthetic fixture database under the default Agentop state directory. I checked that the database contained only those fixture rows, removed it, and reran with an explicit temporary `AGENTOP_HOME`. The installed service has no code that uses this file.
- UI unit tests passed 270 of 270. The production TypeScript check and build passed. The shipped-skill discovery regression also passed. Vite printed its chunk-size advisory. An additional strict type check of the four touched Playwright files passed using `@types/node@24.10.1` installed in a temporary directory. The repository's production TypeScript configuration includes `ui/src` and Playwright transpiles its own tests.
- The focused browser run passed all 8 remote and Relay cases. The final matching-build browser suite passed 90 of 94, including the new connected bridge case. Only the four baseline failures below remained.
- The four known browser failures are Progress Viewer action ordering around Refresh (can read an empty action list), the Reception toggle expectation, and strict-mode locator collisions for Agent in the dialogue test and Close in the settings test. M4A3 reproduced all four on `0059542` with its own matching build. The fresh baseline rerun reproduced the last three. Progress Viewer passed on that rerun, consistent with the observed timing dependence. The baseline commands and output summaries are in `docs/evidence/P1R2-M4A3/independent-validation.md` and the corresponding Relay track artifact.

## Operating examples and owner pilot

Enable **Remote bridge** under the source service's **Status → Plugins**, sign the intended browser or desktop client in to both services, save the destination under a unique name, then open the managed writable source terminal in that client. Service startup installs the shipped `remote-send` skill for installed Claude Code and Codex tools. Codex reads it at session start. The fixture setup also demonstrates plugin activation over the authenticated PATCH endpoint.

```sh
# Execute in the approved managed source pane after starting both approved test services.
agentop remote list --json
agentop remote list --connection 'Desk' --json
agentop remote send --connection 'Desk' --session 'default/target-y' --stdin --json <<'PROMPT'
Literal Unicode 🧪 and shell characters: $HOME | `echo example`
PROMPT
agentop remote send --connection 'Desk' --project 'work' --text 'Check the approved pilot task' --json
printf '\000\377\n' > /tmp/agentop-pilot-fixture.bin
agentop remote send --connection 'Desk' --session 'default/target-y' --file /tmp/agentop-pilot-fixture.bin --json
```

A submitted receipt proves terminal submission with Enter. The fake terminal verified bytes and framing. It exercised neither real agent completion nor provider/model behavior. The binary envelope is plain text awaiting explicit decoding, with no automatic destination file creation. Browser background scheduling can expire a lease. Reopen the source terminal in the intended client when rebinding is needed. Inspect the destination after an unknown outcome before considering a fresh invocation.

Owner-only follow-up is to review and authorize deployment, build the matching UI on both approved services, confirm the real hostname, certificate trust and HTTPS/WSS forwarding, and pilot the supported native desktop WebView/keychain and production proxy with disposable authorized destinations. A live Wolfdrawer send and validation with a real model require separate authorization. M4 lifecycle resets and metrics remain implemented and independently tested in isolation. Live Fox has not activated M4. The validation used temporary processes and tmux sockets, and involved no owner service restart or deployment, live bridge send, or manual clear of Fox, Paxton or Workers.
