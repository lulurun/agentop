# Frontend library and client-owned remote send

Status: proposed replacement design for owner review. This document describes the next implementation, not the behavior shipped in v2.18.0. Implementation is held while this design is reviewed.

## 1. Direction and ownership

The browser or desktop client owns the user's saved connections, aliases, signed-in access, session views and terminal connections. A source agent names the destination as the user named it. The client resolves that destination and enters the prompt through its ordinary terminal connection.

The frontend JavaScript library is core. Remote sending and project behavior are plugin extensions:

| Owner | Responsibilities | Public API |
|---|---|---|
| Core frontend library | Read UI-owned hosts and sessions; manage scoped client context, plugin extensions and normal terminal input | `agentop.getHosts()`, `agentop.getSessions(host)`, `agentop.terminal` |
| Remote Send plugin | Resolve a user's remote-send request, compose a prompt and use core terminal input; expose its CLI and skill integration | `agentop.plugin.remote_send(text, session, host)` |
| Projects plugin | Read its own UI project state, expose project membership and the current Coordinator reference | `agentop.plugin.projects.getProjects(host)`, `agentop.plugin.projects.getProjectSessions(host, project)` |
| Project Relay plugin | Keep Relay-owned project and Paxton behavior in its own extension | Its own plugin namespace and project-role metadata |

There is no core `getProjects()` and no project Coordinator selection inside the core library. A plugin can use the core library without Remote Send or Projects being installed or enabled. The Remote Send module does not become part of the core bundle through an eager import.

No new screen or picker is required. The user continues to ask an agent to send a prompt or a source-host file.

## 2. User flow

The user speaks in session B on host Y:

> Please say hi to sessionA on hostX.

The source agent uses the CLI/skill to issue a request equivalent to this client-side call:

```js
await agentop.plugin.remote_send("hi", "sessionA", "hostX");
```

The source host does not resolve `hostX`, know its client alias mapping, discover its sessions, or hold its credentials. The browser or desktop client performs those steps against its own state.

```mermaid
sequenceDiagram
    participant Y as Host Y / source agent
    participant R as Generic core request relay
    participant C as Client core library and UI state
    participant P as Enabled Remote Send plugin
    participant T as Client terminal connection
    participant X as Host X / existing PTY bridge
    Y->>R: Named method and arguments, request ID
    R->>C: Forward to the bound authenticated client
    C->>P: Dispatch registered remote_send operation
    P->>C: Read UI host/session snapshots
    C-->>P: Resolve hostX and sessionA
    P->>T: Paste text and submit through normal keyboard transport
    T->>X: Existing authenticated terminal WebSocket
    X-->>T: Generic input acknowledgement
    P-->>Y: Receipt through the core request relay
```

Host X still runs its existing service and tmux PTY bridge. That is how ordinary client keyboard input reaches tmux. Remote Send does not call the service's prompt-delivery, `send`, `submit-prompt`, `prompt-target` or tmux `send-keys` operations.

## 3. Core JavaScript interface

The core library has a versioned, typed interface available to trusted client code. `agentop` is the client-side facade; it is not a Node.js library that a remote host imports to gain access to the browser.

```ts
interface Snapshot<T> {
  readonly state: "ready" | "not_loaded" | "stale" | "disconnected";
  readonly items: readonly T[];
  readonly updatedAt: number | null;
}

interface HostView {
  readonly id: string;
  readonly name: string;
  readonly alias?: string;
  readonly connected: boolean;
}

interface SessionRef {
  readonly hostId: string;
  readonly sessionId: string;
}

interface AgentopClient {
  readonly apiVersion: 1;
  getHosts(): readonly HostView[];
  getSessions(host: string): Snapshot<SessionView>;
  readonly terminal: TerminalInputApi;
  readonly plugin: PluginExtensions;
}
```

`SessionView` is a sanitized projection of session data already held by the UI: stable identity, display name, tool, running/writable state and existing grouping metadata. It contains no credentials. Public values are read-only copies or immutable views and cannot mutate the UI store.

Host arguments accept a stable UI connection ID or an exact UI alias/name. A duplicate alias is an error with candidate IDs; neither an active host nor the first matching host is selected by guess. A session is identified by `(hostId, sessionId)`, because session IDs alone are not globally unique.

Plugin and agent-request contexts capture the source host, source session and exact client instance when a request starts. Switching the active UI connection does not rebind an in-flight request. Destination identity is also pinned after lookup; renaming an alias cannot silently redirect input elsewhere.

The facade does not expose bearer tokens, service tokens, private plugin capabilities, raw storage objects or arbitrary authenticated HTTP clients to source agents.

## 4. Getters read UI state only

`getHosts`, `getSessions`, `projects.getProjects` and `projects.getProjectSessions` are synchronous reads of client-owned state. They do not make REST requests, open terminal connections, run shell commands, start sessions, refresh state or ask a service to resolve a target.

```js
const hosts = agentop.getHosts();
const sessions = agentop.getSessions("hostX");
if (sessions.state !== "ready") {
  throw new Error("Host X session data is not ready in this client");
}
```

The normal UI connection lifecycle continues to synchronize UI state with its connected services. That background synchronization is separate from calling a getter. The same snapshots feed visible lists, the frontend library and plugins; there is no second SDK discovery cache or extra fetch path inside Remote Send.

The current application keeps only the active connection's session map. The replacement needs per-connection snapshots and connection lifecycle state, retained across UI switching. Connections the UI regards as connected keep their normal metadata subscriptions; a merely saved address is not automatically considered connected. Disconnect, sign-out and lost event synchronization mark the corresponding snapshot unavailable or stale.

Project snapshots are maintained by the owning plugin's normal UI lifecycle while that plugin is enabled. If its data has not loaded, the getter returns `not_loaded`. It does not secretly fetch it. Sending fails with a useful data-not-ready error until the UI has synchronized the required state. Stale cached records can be displayed as stale but cannot authorize a new send.

## 5. Core terminal input

The frontend library provides reusable normal terminal-input primitives. Remote Send calls those primitives rather than implementing another delivery backend.

```ts
interface TerminalInputApi {
  paste(target: SessionRef, text: string): Promise<InputReceipt>;
  pressKey(target: SessionRef, key: "Enter" | "Escape" | "Tab"): Promise<InputReceipt>;
  sendText(target: SessionRef, text: string, options: { submit: boolean }): Promise<InputReceipt>;
}
```

`sendText(..., {submit: true})` coordinates paste and Enter using the ordinary client terminal path. It preserves multiline text, Unicode and the supported agent tools' paste/submit timing. It queues whole submissions for a target inside that client so two plugin requests cannot interleave their text and Enter.

The target comes from a ready UI session snapshot. Input requires a live, writable, managed session and an authorized terminal connection. If the UI lists the target but has no mounted terminal view, the core terminal manager may establish its normal ticket/WebSocket attachment without selecting a visible tab. This is ordinary connection establishment for writing, not an SDK discovery request.

Visible terminals and background writers share one client terminal manager and its input coordination. The SDK honors registered input ownership and known draft guards. It must not erase an owner's draft, send Ctrl-C to seize input, resume an exited session, start a session, or substitute another destination.

The existing PTY server remains responsible for authorizing an attachment and forwarding keyboard bytes. If the current protocol lacks an input acknowledgement, add a generic input ID/acknowledgement to that core transport. An acknowledgement means the PTY bridge accepted the input bytes. It does not prove that the agent understood the prompt or completed the task. Native input or another client remains ordinary concurrent terminal activity; the SDK must not claim isolation it cannot establish.

## 6. Lazy plugin extensions

The core owns only a generic extension registry, loader and lifecycle. Plugins supply their own implementations, data and types.

- The build publishes a map from a known plugin ID to a lazy module factory. Core code must not statically import that plugin's runtime implementation.
- A client fetches and evaluates a plugin module only after the plugin is enabled for a relevant connection. A disabled Remote Send plugin has no polling task, request handler or terminal writer running in the client.
- Enabling creates a connection-scoped plugin instance, registers its exports/operations and initializes its own UI state. Pending module loading is distinct from a missing or failed plugin.
- Operations validate enablement for their owning connection on every call. A module loaded for one host does not grant permission to use the feature on another host where it is disabled.
- Disabling disposes the instance, unregisters its operations, cancels pre-dispatch work and rejects new calls. If input may already have been written, its receipt remains `unknown` rather than being retried.
- Browser module caching is not an active plugin instance. After first activation, JavaScript may remain cached until a page reload, but disabled code has no registered operations or background work.

The existing eager frontend plugin registry must be replaced for these modules; hiding an eagerly imported function behind an enabled flag does not satisfy this design. Modules still ship as part of the trusted app build. A service never supplies an executable JavaScript URL or implementation.

### Remote Send

When enabled, the plugin adds:

```js
await agentop.plugin.remote_send("hi", "sessionA", "hostX");
```

The plugin resolves host and session selectors from the core UI snapshots, validates the request, and uses `terminal.sendText`. Its public API and CLI retain inline text, stdin and file-content use cases. Missing, ambiguous, stale, signed-out, unbound or unwritable destinations fail explicitly. No new sign-in or connection-name registry is introduced.

### Projects

When enabled for the target host, the Projects plugin adds:

```js
const projects = agentop.plugin.projects.getProjects("hostX");
const members = agentop.plugin.projects.getProjectSessions("hostX", "my-project");
```

These getters expose only the Projects plugin's UI state. Project entries include the currently known Coordinator session reference when it exists. `--project` sends use that plugin-owned reference and fail if it is unavailable, ambiguous or stale. They never start a Coordinator or choose a Worker by guess.

Relay-owned projects retain their own plugin namespace and Paxton mapping. Project-role discovery is provided by the owning plugin, not moved into core or hard-coded into Remote Send. The source skill can compose enabled plugin APIs to obtain a session reference and then call Remote Send.

## 7. Source-agent request channel

Calling a browser function from a process on host Y still requires a transport. That transport is a generic core client-call facility, reusable by client plugins. It does not implement remote sending, project discovery or destination selection on the server.

The source CLI submits a bounded, versioned operation envelope to its own service through its existing local CLI/API access. The service validates access and the local source-session identity, then forwards the envelope privately to the exact authenticated client bound to that source session. The binding is established by the normal client terminal attachment. A core client-call stream or control channel carries requests and receipts. The service does not own a remote-host registry or perform the SDK's lookups. It can carry sanitized results explicitly requested by the agent, but it never obtains the client's connection storage or destination credentials.

Example envelope:

```json
{
  "version": 1,
  "requestId": "unique-id",
  "method": "plugin.remote_send",
  "arguments": ["hi", "sessionA", "hostX"]
}
```

The CLI can be a thin Remote Send entry point over a generic core client-call command. It requires no Node.js browser environment, Linux `SO_PEERCRED`, macOS peer-credential adapter, private Unix ingress socket or additional user authentication setup. Existing local CLI/API access and existing client/service authentication remain in force. The source service knows its own source session and the attached client route; it never resolves `hostX/sessionA`.

One request binds to one client instance. If two client instances compete for the source binding, resolve ownership explicitly through their attachment lifecycle or fail as ambiguous; never broadcast executable requests or payloads to every signed-in client. Switching connections in the owning client preserves the route. Closing or disconnecting that client yields a bounded failure or uncertain outcome.

The example JavaScript call describes the API, not a requirement to evaluate host-supplied JavaScript. The dispatcher invokes only explicitly registered method names with validated JSON arguments. Core registers its permitted read methods; enabled plugins register their own operations. The dispatcher does not use `eval`, `Function`, arbitrary module imports, user-supplied property traversal or script tags. Ordinary terminal output, file contents, logs and echoed code never trigger a call. The explicit CLI/control request path also works when an agent captures subprocess stdout rather than forwarding raw terminal escape sequences.

The trust boundary is the user's existing access to the source service and client, not isolation between programs running as the same operating-system user. No destination credentials are copied to that source service. Source-controlled arguments cannot supply a new destination URL or bypass client-local host and plugin checks.

## 8. Files, receipts and security

The CLI reads files on the invoking source host. Text remains text. Binary data is encoded as base64 and clearly labeled with filename, original byte count and checksum. Base64 is not encryption. Serialization and encoding overhead count toward the bounded request and terminal payload limits; no silent truncation, partial chunked sends, automatic decoding or file creation is added.

Core transport permits HTTP/WS only on loopback and requires valid HTTPS/WSS for remote network connections. It reuses the client's existing credentials and certificate checks. TLS termination and trusted endpoints retain their existing ability to read the message. SDK getters and plugin-visible metadata never contain credentials.

The client serializes request execution and records request IDs and outcomes. Reconnection, duplicate envelopes, plugin enable/disable and multiple UI instances must not repeat a send. A relay that lost a client after dispatch cannot automatically hand the same operation to another client. Browser-memory loss must produce an uncertain outcome, not authorize replay.

Receipts distinguish pre-dispatch failure, acknowledged terminal input and unknown outcome. They identify the resolved host/session and original request ID. They do not claim task completion or automatic replies. No automatic retry follows an unknown write. Routine logs record IDs, state and bounded error codes rather than prompt/file contents or credentials.

## 9. Migration and verification

The next implementation introduces the core UI state/library, generic client-call transport and lazy plugin extension lifecycle before moving Remote Send onto those primitives. Projects supplies its own SDK extension. The existing server-owned Remote Bridge ingress, queue and delivery implementation is retired from the new path. The unreleased macOS peer adapter is preserved as historical work but is not the solution to this direction.

Keep existing local `agentop send`, ordinary terminals, Projects and Relay execution behavior working. The Fox worker-cleanup, action-reset and token-metrics changes are not part of this replacement and must be preserved. Legacy v2.18 remote routes are unused by the new client path; any temporary compatibility endpoints must be explicitly documented and remain isolated from the frontend library. Their eventual removal needs a stated compatibility policy, not a silent change to ordinary session input.

Implementation acceptance must demonstrate:

1. Core host/session APIs work with every feature plugin disabled. The core build has no runtime dependency on Remote Send or Projects.
2. Getter calls perform zero network requests, and all returned data matches the UI's own per-connection state. Missing and stale data are explicit.
3. Remote Send and Projects modules are not requested/evaluated before enablement. Disable removes operations and background work; enablement remains scoped to each connection.
4. Exact aliases and session names resolve in the client, including duplicate names, multiple hosts, switching views, missing data and disconnects.
5. A real source-agent CLI invocation reaches the correct client through the generic channel even when stdout is captured. No arbitrary JavaScript or normal terminal output is executed.
6. An end-to-end send reaches the destination via the ordinary client terminal WebSocket. Network assertions reject use of server remote-send/prompt-target APIs or SDK-triggered discovery GETs.
7. Project Coordinator and Relay Paxton selection comes from the owning plugin's UI state and fails safely when that plugin or role is unavailable.
8. Draft/read-only guards, paste timing, multiline Unicode, binary envelopes, bounded payloads, duplicate IDs, lost acknowledgements and multiple client instances behave as specified.
9. Linux and macOS source CLI flows run natively, alongside browser and desktop-client tests. A mocked platform flag is not sufficient proof of macOS support.

The next implementation plan will be derived from this design after owner review. No replacement client SDK or new remote-send execution path is implemented by this design-only change.
