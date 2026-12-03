# Remote bridge

This page describes the v2.18 server-bridge implementation. Its proposed replacement, including a core frontend library and lazily loaded Remote Send and Projects extensions, is in [Frontend library design](0_03_01_frontend-sdk.md).

Remote bridge is an opt-in source-service plugin for `agentop remote`: a managed source session can ask its current browser or desktop client to discover and send a prompt to another saved connection. Enable `remote-bridge` in the source service's Status plugins. The shipped `remote-send` skill teaches agents this workflow; `agentop serve` installs shipped skills as described in [skills](../src/agentop/skills/README.md). Local `agentop send` and the `handoff` skill still work independently.

## Availability and routing

The source ingress requires Linux Unix peer credentials. Run the CLI inside the managed source terminal, opened in a signed-in, current browser or desktop client with the plugin enabled. The terminal attachment binds that source session to one client instance; a competing client cannot take its active lease. The client holds destination connections and credentials, so it must remain open and signed in to both services. Switching connections in the same client can leave the source bridge running in the background; it is not a durable service independent of that client. Closing the page releases bindings; disconnection, sign-out, a closed source session or missed renewals expire them (leases last 15 seconds). Reopen the source terminal in the intended client if the binding is unavailable. Requests expire after 30 seconds. Update both services and the client bundle together. The destination needs the prompt-target API for project routing and the request-ID prompt submission endpoint for all sends.

The connection is an exact saved alias, or its service name if no alias exists. `agentop remote list` lists saved names; `agentop remote list --connection 'B'` lists projects and writable sessions. A session name or ID is exact; use `PROJECT/NAME` to disambiguate. Only running, managed, writable sessions are eligible. `--project` resolves the active Coordinator or Paxton, never an arbitrary session; `default` has no Coordinator. No session is launched. See [CLI examples](0_08_cli.md#18-remote-opt-in-remote-bridge-plugin).

## Trust and transport

The source CLI uses a private Unix socket; the service checks peer credentials and the managed terminal ancestry. The client uses its existing sign-ins, not a new authentication flow. Destination credentials stay in the client and are not passed to the source CLI or source service. Prompt contents travel through the source service and client to the destination, so all of them must be trusted.

Bridge HTTP requests require HTTPS for remote hosts; HTTP is allowed only for loopback. The source terminal attachment uses WSS over HTTPS (WS only on loopback HTTP). A remotely loaded HTTP client cannot use the bridge. Use a trusted TLS reverse proxy or direct TLS for remote connections, with a certificate valid for the connection hostname and trusted by the client. Configure the proxy to forward the API and WebSocket upgrades at the configured base path without redirects; bridge requests reject redirects. The TLS-terminating proxy can read credentials and prompts, and its upstream link must also be trusted or protected. See [security and proxy choices](0_06_security.md#3-remote-access) and [setup](1_setup.md).

## Payloads and receipts

`--text`, `--stdin`, and `--file` are exclusive. `--file` reads a regular file on the invoking source host. Valid nonblank UTF-8 without unsafe controls is sent as text, preserving its contents. Binary, invalid UTF-8, unsafe-control, empty and whitespace-only files are sent as an explicit `encoding=base64` envelope with an escaped basename, byte count and SHA-256. Base64 is encoding, not encryption; it does not execute, decode, or create a file at the destination.

Prompts must be nonblank and at most 100,000 Unicode code points. The destination request and bridge frame each have a 512 KiB serialized limit. JSON escaping, destination metadata (the CLI reserves 4096 bytes), and base64 expansion plus envelope overhead count, so the usable file size can be much smaller than either limit. Oversized or unreadable files fail before dispatch; nothing is truncated or split.

A `submitted` receipt identifies the resolved connection, project and session and means the terminal received the prompt with Enter; it does not mean the agent completed the work. A `failed` receipt reports the reason and may list matches. `unknown` means dispatch may have happened: inspect the destination before considering a retry, and never retry automatically. `--json` provides the structured receipt. The bridge does not return the work result automatically.

Before terminal input, the destination records the request ID under the signed-in client ID. It refuses a repeat for five minutes, including after a service restart or client token renewal. The record contains IDs and an expiry time. The destination refuses new submissions if its reservation store is unavailable or holds 4,096 unexpired reservations. Each new CLI send has a fresh ID.
