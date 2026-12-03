# Frontend library and tmux-session registry

The frontend owns host connections and a shared registry of tmux sessions shown by its UI. Server-owned Remote Bridge has been removed. [Remote Send](0_12_10_remote-send.md) composes this registry with core terminal input and generic client calls.

## Core interface

```js
agentop.getHosts();
agentop.getSession("hostX", "worker");
agentop.getSession("hostX", "worker", { where: "Sessions" });
agentop.getSession("hostX", "Coordinator", { where: "Projects", project: "xyz" });
agentop.getSession("hostX", "Paxton", { where: "Project Relay", project: "xyz" });
agentop.getSession("hostX", "Alice", { where: "Dialogue", project: "dialogue-id" });
```

`getSession(host, name)` searches only `Sessions`. Names, prefixes and project names match exactly. Hosts accept stable connection IDs or exact UI aliases/service names; ambiguous aliases fail. There is no fallback to another scope, project, host, session, Coordinator or Paxton.

A ready host with no matching registration returns `undefined`. Multiple different sessions with the same scoped name throw `SessionLookupError` with code `ambiguous`. A host whose snapshot is `not_loaded`, `stale` or `disconnected` throws with code `unavailable`. An unknown or ambiguous host throws `HostLookupError`.

Each returned frozen record contains `hostId`, `sessionId`, `name`, `where`, `prefix`, `project`, `tool`, `running` and `writable`. The underlying terminal identity is `(hostId, sessionId)`. The lookup identity is `(hostId, where, project, name)`. `prefix` serializes `[where, project-or-null]` as JSON so separator characters cannot collide. Duplicate registrations of the same underlying session do not create ambiguity.

`getHosts()` and the existing `getSessions(host)` snapshot read remain available. The latter returns sanitized managed tmux session rows across all groups, including the explicit `ready`, `not_loaded`, `stale` or `disconnected` state and update timestamp. Scoped lookup uses only registered tmux sessions.

Getters synchronously read client memory. They do not fetch, refresh, open sockets, sign in, run commands or resolve destinations on the service. Normal UI subscriptions own synchronization. A saved host is not connected until the UI opens it. Per-host snapshots survive switching the active view; sign-out and forgetting remove that host's registrations. Returned data contains no tokens, raw clients, URLs or private storage.

## Registration and lifetime

Trusted UI code registers an already known session and receives an unregister function:

```js
const unregister = agentop.register({
  hostId: "connection-id",
  sessionId: "stable-session-id",
  name: "Worker",
  where: "Custom view",
  project: "xyz",
});
// When that view no longer owns the registration:
unregister();
```

Registration requires a ready host and an existing managed tmux session. Registration does not create or start a terminal and never changes its permissions.

The Sessions UI registers its default-project tmux sessions under `Sessions`. Each plugin supplies a `registerSessions(hostId, sessions)` contribution from the same data its UI uses. The normal frontend lifecycle registers and disposes those contributions. The core registry has no project, dialogue or role resolver and needs no plugin-specific getter or extension loader.

Projects contributes sessions belonging to its loaded project list under `Projects`; Project Relay contributes its own projects under `Project Relay`. The existing Coordinator and Paxton UI state keeps ownership of their roles. Dialogue registers its own tmux sessions, including its Coordinator, under `Dialogue` and its dialogue ID. Its two agents use their names from the dialogue UI. Dialogue permissions remain read-only; being discoverable never makes an orchestrated session writable.

A plugin that has not loaded its UI data contributes nothing. Disabled plugins contribute nothing; disabling removes previous contributions. One plugin's failure does not prevent other scopes from registering. Normal plugin data refreshes rebuild contributions without lookup-triggered requests. Changing the active view does not discard another connected host's known registrations.

The live session snapshot is authoritative. When a session is closed and the UI moves it to History, the removal event or replacement full snapshot removes all its registrations, including manual registrations. History is never a source for the registry. A reused session ID with a different creation timestamp invalidates old manual registrations. Renaming a session updates the UI-owned registration. A stale snapshot cannot satisfy a lookup; a reconnect must supply a fresh full snapshot first.

## Remote Send migration

The old plugin, Unix ingress, queue, receipts, attachment capabilities, destination prompt-target and submit-prompt endpoints, CLI, bundled skill and frontend delivery implementation are removed. Old clients must reload and cannot use their v2.18 Remote Bridge path against this service. See [Remote Bridge retired](0_12_10_remote-bridge.md).

The replacement Remote Send resolves a destination through this core registry and writes through ordinary authenticated terminal WebSocket keyboard input. Core exposes `terminal.paste`, `pressKey` and `sendText`, shared with visible terminals. The opt-in client module is loaded lazily and registers `plugin.remote_send`; the generic source request relay only forwards named method/JSON envelopes to the exact attached client. Destination lookup, input guards, tool timing and sending remain in the frontend. See [Remote Send](0_12_10_remote-send.md) for the CLI, JS interface, acknowledgements, limits and migration.

Local `agentop send`, ordinary terminals, Input, Dialogues, Projects and Project Relay retain their existing execution paths. No release or live deployment is part of this change.
