---
name: remote-send
description: Send a user's prompt or source-host file contents to a session or project Coordinator on a named Agentop connection, through the current browser or desktop client. Use for requests such as telling connection wolfdrawer session xyz-dev to do a task, or sending a long prompt or file to another connection. Local-only session handoffs use handoff instead.
---

# Send through an Agentop connection

The user's instruction to send authorizes that send; do not ask for another confirmation. The source must be a managed session in a signed-in browser or desktop client with the opt-in Remote bridge enabled. The client must remain available and signed in to the destination. Do not add an authentication flow or start a session.

Use the exact connection alias the user names (or service name when there is no alias). Send to the exact session name or ID, using `PROJECT/NAME` if a project scope is given; `--project` instead targets that project's active Coordinator or Paxton. Do not substitute a different role. Discover only if information is missing or a destination is ambiguous: `agentop remote list` lists connections, and `agentop remote list --connection 'B'` lists projects and writable sessions. Report missing or ambiguous destinations and ask the user to resolve them; do not guess.

Preserve the requested prompt, including its task, formatting and newlines. For multiline text use stdin with a quoted heredoc delimiter absent from the text, or a source file; never interpolate prompt contents into shell code. For an existing file use `--file` with its safely quoted path: the CLI reads it on this host and sends its contents. Do not wrap, summarize, decode, execute, or alter file contents. Examples:

```bash
agentop remote send --connection 'wolfdrawer' --session 'xyz-dev' --stdin <<'AGENTOP_PROMPT'
Do the task exactly as requested.
AGENTOP_PROMPT
agentop remote send --connection 'B' --project 'P' --stdin <<'AGENTOP_PROMPT'
The user's long prompt goes here.
AGENTOP_PROMPT
agentop remote send --connection 'B' --session 'Y' --file '/path/to/file'
```

For exact text without a final newline, use a file or another byte-preserving stdin source. `--file` sends ordinary UTF-8 text as text; binary, unsafe-control, empty and whitespace-only files use a labeled base64 envelope. It does not create a destination file. Size limits can reject a send; do not truncate or split it.

Report the resolved connection, project and session and the receipt. `submitted` means the prompt was delivered to the terminal with Enter, not that the work completed. On `unknown`, tell the user to inspect the destination before any retry; never retry automatically. Report failures and their available matches. No live result comes back automatically.
