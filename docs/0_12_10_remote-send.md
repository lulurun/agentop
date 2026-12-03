# Remote Send

Remote Send is an opt-in client module. Enable **Remote Send** in Settings → Plugins on the source connection. The destination needs the core terminal input protocol, not this plugin. The `remote-send` manifest and CLI have no service prompt executor, destination resolver, request poller or Unix socket ingress.

The source session must be open in exactly one authenticated client instance. That client must already know the destination host and session through its ordinary UI synchronization. Open the destination connection first if its snapshot has not loaded. Projects, Project Relay and Dialogue register scoped names when their UI data loads; lookups never fetch or start anything.

```sh
agentop remote list --json
agentop remote list --connection 'Desk' --json
agentop remote get --connection 'Desk' --session 'Worker' --json
agentop remote send --connection 'Desk' --session 'Worker' --text 'Please run the checks.' --json
agentop remote send --connection 'Desk' --session 'Coordinator' --where 'Projects' --project 'xyz' --stdin --json <<'PROMPT'
The complete prompt, including literal $characters and `backticks`.
PROMPT
agentop remote send --connection 'Desk' --session 'Paxton' --where 'Project Relay' --project 'xyz' --file '/source/path/brief.txt' --json
```

`--session` is always the exact registered name. `--where` defaults to `Sessions`; `--project` narrows that scope and does not choose a role or change the default prefix. A missing name fails rather than guessing another role, project or host. Dialogue agents can be discovered but remain read-only.

The CLI reads files on its source machine. UTF-8 text keeps its contents, including CRLF. Binary/non-text files become an explicit base64 envelope containing a JSON-escaped filename, original byte count and SHA-256 checksum. There is no automatic decoding, destination file creation or execution. Text has a 100,000-character limit; file reads and serialized envelopes are also bounded. Oversize content fails before input without truncation.

`--service` selects the invoking machine's existing loopback service URL, useful when it runs on a nondefault port. It is never a destination URL. The CLI uses its existing source service token to sign in an ordinary 60-second client for the command, then submits the generic call with that client token. It adds no interactive sign-in setup or destination credentials. HTTPS verification stays enabled; loopback TLS names must match their certificates. CLI loopback traffic bypasses environment proxies and rejects redirects.

## JavaScript

```js
const target = agentop.getSession("Desk", "Worker");
await agentop.terminal.sendText(target, "Please run the checks.", { submit: true });
await agentop.plugin.remote_send("Please run the checks.", "Worker", "Desk");
await agentop.plugin.remote_send("Review this project.", "Coordinator", "Desk", {
  where: "Projects", project: "xyz",
});
```

The plugin method is exposed after its module loads. Direct JavaScript calls use the selected source session on the current connection. An agent call carries its bound source reference explicitly and is unaffected by active-view switches or alias renames after resolution. Destination IDs, session creation identity and the source client are pinned before input.

The module is a trusted app-built lazy chunk. An initially disabled plugin has no module fetch, registered operation or writer. Disabling removes operations and cancels work that has not written. Previously fetched JavaScript may remain in the browser cache; a saved function still rechecks the current source connection's registration.

## Transport and receipts

`agentop client-call METHOD --arguments '[...]' --json` is the generic source transport. Core permits `getHosts`, `getSessions` and `getSession`; enabled client modules explicitly register their own operations. It cannot call `terminal.sendText` directly or evaluate JavaScript. Ordinary terminal output is binary PTY data and never invokes a client operation.

The authenticated loopback API accepts a bounded versioned envelope and forwards it over the source session's ordinary terminal control channel to one exact attached socket. It knows only the local source, its creation identity and attached client route. Two competing attachments fail; requests are never broadcast or handed to another client after disconnect. A persistent generic ledger reserves timestamped IDs before forwarding. Duplicate IDs fail and expired envelopes cannot be replayed after ledger cleanup. The service has no destination connection registry, credentials, project resolver or remote delivery task.

The shared frontend terminal manager uses ordinary authenticated tickets and PTY WebSockets for visible and background sessions. SDK input waits for the tmux attachment's generic readiness frame, queues an entire submission, sends a bracketed paste, waits for the supported tool's paste timing, then sends Enter. Codex uses its existing size-scaled settle timing. Background connections stay attached until the UI session/connection lifecycle removes them, so an acknowledgement is not followed by immediately killing the tmux attach process.

Known UI scrolling/selection and terminal drafts, SDK pastes awaiting an explicit key, saved Input-bar drafts and active UI input ownership block new SDK submissions. Remote Send does not erase drafts, leave copy mode, interrupt agents, resume sessions or create targets. Other clients and native tmux users remain concurrent terminal activity; this client cannot promise isolation from them.

A successful JSON result is `status: "ok"` with an `accepted` input receipt identifying the pinned destination. It means the normal PTY transport accepted the paste and Enter bytes, not that an agent understood or completed the task. `failed`/exit 1 means the request was rejected; `unknown`/exit 2 means input may have landed. Unknown input is never retried and marks that terminal as requiring owner inspection before another SDK send. Disabling or losing the source after a possible paste also leaves an unknown outcome.

Source client calls time out after 45 seconds; terminal readiness and each input acknowledgement are bounded to 10 seconds. Timestamp validation tolerates at most one minute of clock skew. A lost reply cannot authorize another client to repeat the write.

## Migration

The old `remote-bridge` plugin and its routes remain removed. Enable the new `remote-send` plugin on the source and reload the client after upgrading. Both services need the new core terminal protocol (API v2 revision 2) for Remote Send; ordinary manual terminals remain usable against older services. Old `--project`-only remote commands must now name the scope and session explicitly. Local `agentop send`, Input, Dialogues, Projects and Project Relay keep their execution paths.
