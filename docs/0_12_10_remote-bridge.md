# Remote Bridge retired

The server-owned Remote Bridge has been removed. This includes the `remote-bridge` plugin, Unix ingress socket, request queue and receipts, terminal attachment capabilities, destination `prompt-target` and `submit-prompt` routes, old frontend bridge poller and delivery code, `agentop remote` CLI and bundled `remote-send` skill.

The client-owned replacement is [Remote Send](0_12_10_remote-send.md), under the new `remote-send` plugin ID. Existing v2.18 clients cannot use their old Remote Bridge flow against this service. Reload clients after upgrading. Old configuration flags, ingress socket files and `remote-submissions.sqlite3` files are inert; this change does not delete user state. The bundled `remote-send` skill now uses the new client-call CLI; service startup updates agentop-managed copies.

Ordinary terminal WebSockets, local `agentop send`, Input, Dialogues, Projects and Project Relay keep their existing behavior. The shared frontend tmux-session registry is described in [Frontend SDK](0_03_01_frontend-sdk.md).
