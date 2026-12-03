---
name: remote-send
description: Send a prompt or source-host file to a named connection and registered tmux session through the attached Agentop client. Use local handoff for same-host session tasks.
---

Run from the managed source session attached to the user's browser or desktop client. Remote Send must be enabled on the source connection. The destination must already be connected and known to that client. Do not create another host registry, copy destination credentials, start a target, or call service prompt-delivery endpoints.

Use exact host aliases and session names. The default scope is Sessions. Specify the scope and project for other views:

```sh
agentop remote send --connection 'hostX' --session 'worker' --text 'Do the requested task.' --json
agentop remote send --connection 'hostX' --session 'Coordinator' --where 'Projects' --project 'xyz' --stdin --json <<'PROMPT'
The user's full prompt goes here.
PROMPT
agentop remote send --connection 'hostX' --session 'Paxton' --where 'Project Relay' --project 'xyz' --file '/source/path/brief.txt' --json
```

`remote list [--connection NAME] --json` reads the client's current host/session snapshots. `remote get --connection NAME --session NAME [--where PREFIX --project ID] --json` checks a scoped registration. These reads do not refresh or connect hosts. For a nondefault source service port, pass `--service http://127.0.0.1:PORT`; this is the source service, not the destination.

Files are read on the invoking source host. Binary/non-text content is labeled base64 with its filename, byte count and checksum; sending does not decode it, create a destination file or execute it. Quote inline text literally or prefer stdin/file for long content. Oversize inputs fail without truncation.

Report the returned receipt. Accepted input means bytes reached the normal terminal transport, not that an agent completed the task. Exit code 2 and `unknown` mean input may already have landed: inspect the destination before retrying. Draft, stale, ambiguous, disconnected or read-only errors require fixing the named condition, not choosing another target. Dialogue agents remain read-only. Do not send an automatic reply unless the user requests one.
