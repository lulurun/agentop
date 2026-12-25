# Backlog

Everything agreed, suggested, or still to check, and not done yet. It replaces the backlog in the old `plan.md` (section 9), the open items of its phases, and the November 2026 outside review (`review-2026-11.md`); both files are in git history. What is built is described from [0_00_design.md](0_00_design.md).

**Priorities**

| | Means |
|---|---|
| **P1** | Next. Guards everything else, or can hurt the owner's own machine or data |
| **P2** | Soon. A real defect or gap, but rare or with a workaround |
| **P3** | Later. An idea or a nice-to-have, not scheduled |

Review findings keep the review's status: *read in code* (the mechanism is in the code; not seen running), *proven live*, or *idea*. File:line references were checked on 2026-11-19.

## P1

### Tests for the parts an agent CLI update breaks

[CI runs the checks](1_setup.md#checks), but the agent CLIs update often, and the parts that depend on them break silently: `send_text` (paste then Enter, `harnesses/base.py`), the trust prompt (`harnesses/claude.py`), idle detection (`actor.py`), the screen parsers.

- Idea: a scheduled job that starts each installed CLI in tmux and checks its ready marker and a paste, to catch CLI updates.
- Missing tests, first from screens captured from each CLI: `scanner.py`, `actor.py`, the session-meta parsing in `claude.py` and `antigravity.py`, the dialogue `parser.py`, `ClientStore` concurrency. vitest covers pure modules only; the `tmux_server` fixture is opt-in, not autouse.
- macOS runs only the `native` suite; whether the whole Python and browser suites pass there is not known.

## P2

### Guarded prompts need tmux 3.7, and nothing says so

`PromptPane` (`core/tmux.py`) reads `#{bracket_paste_flag}`, which tmux has from 3.7. With an older one, Ubuntu 24.04's 3.4 included, it is empty, so `PromptPane.active` never finds a pane and every guarded write (Relay's typing into its sessions) is deferred for good. *Proven* by the tests on 3.4 and 3.5a. Either require 3.7 where agentop is set up, or find another sign that the input takes a paste.

### Slow starts: what M1A2 left

From the launch stages work (2026-12-25, [0_04_sessions.md 6](0_04_sessions.md#6-starting-a-session)). Each *read in code*.

- **Relay's roles still start under the state lock.** Workers are claimed, launched without the lock and recorded; Paxton and Fox (`relay.ensure_role`, from `dispatch`) still launch inside the pass, within a 30 s total budget, as before the shell stage. A role whose shell needs pyenv's 60 s therefore fails (confirmed, retried after 120 s) where a Worker would start. Give roles the Workers' claim, launch, record steps.
- **The service's Relay sweep waits for a Worker's launch.** The sweep thread runs each project's pass in turn; a slow shell in one project delays the others' passes (not their commands). A launch in a helper process, as delivery's `kick` already runs one, would free it.
- **Recovery of Workers off Linux is manual.** Relay finds what an ended agent left running from `/proc` and cgroups ([0_13_01_relay.md 7.10](0_13_01_relay.md#710-recovering-a-worker)). On macOS it cannot tell, so every replacement of an ended Worker needs `fox recover` with the owner's statement; launches which did not start are still retried. `libproc` and a process's environment through `sysctl` could give part of it.
- **Recovery of Workers has not met a real usage limit.** The wait, the message to go on and the move to another tool are tested with fake tools and recorded screens. Watch the first real ones, Codex's above all: its cut-off turn sends no Stop hook.
- **A core session whose uncertain start later succeeds** is adopted by Relay and by a restart, but the app's row for a plain session stays `failed` until the next restart. The tracker could adopt it on its tick.
- **macOS.** The launch line, `/proc` identity fallbacks and the process sampling are tested on Linux only; macOS has no `/proc`, so the start identity is the wall-clock one there.

### Removing a dialogue deletes its project folder

Projects never delete a folder (`agentop project close` keeps it), but a dialogue is a project too, and `agentop dialogue remove` and the Dialogues Remove action `rmtree` its folder (`plugins/dialogue/ops.py`, `remove_dialogue` and `remove_dialogues_by_status`). Decide whether dialogues follow the same rule: mark and drop the entry, keep the folder.

### Service and UI updates in the header

Update can follow `v*` releases (`update_from = "release"`, built 2026-11-18). The desktop app's header offers **Update agentop** (built 2026-11-20); the web app's header has no Update yet, only each service's Status ([design 7.4](0_00_design.md#74-releases-and-the-update-indicator)).

### Desktop app: say which copy is running

When a service already answers on the port, the app uses it (a dev checkout, a unit). It doesn't say whether that is its own copy in `~/.agentop-desktop` or another one.

### Desktop app: trust only its own service

*Read in code.* Whatever answers `/health` on the configured port is treated as the app's service (`desktop/src-tauri/src/service.rs`), and that origin is granted the commands that return the service token and use the keychain (`desktop/src-tauri/src/main.rs`). On a shared host another user's process on that port would get the token. Fix: compare the instance id in `/service` with `service.json` before trusting it.

### Dialogue: write each turn to a file

*Idea.* A turn waits until the screen is still for `idle_seconds` (5 s, 15 s for Antigravity), then scans the scrollback for the BEGIN/END block (`plugins/dialogue/parser.py`). A still screen doesn't mean the turn is done, the text is read back from what the TUI draws, and it depends on each tool's rendering. When no END block is there, the orchestrator pastes a recovery prompt into an agent that may still be working, and fails the turn after its retries (`orchestrator.py`).

- Fix: have each agent write its turn to a file in the dialogue folder, and read the file, not the screen.

### Past-session listing: what is left

- A listing still finds the transcripts of every ended session of the project to order by last use (about 50 ms for 2,000); paging and search cut what is sent, not that scan. Ordering by a stored last-use time would make a page cost its size.
- A thread stuck on slow I/O can't be freed; only a restart does. Run listings in a process that can be killed if this is ever seen.

### Hidden terminals: what is left

From M4A3 (output nobody sees is paused at the service, [0_10_ui.md](0_10_ui.md)).

- The bound relies on tmux discarding output for a client that can't keep up, which tmux has had since 3.1 as far as is known; measured only on tmux 3.7c. An older tmux would buffer a paused client's output without limit, as it does today for a slow browser.
- A pane that is still writing fast when shown again gets tmux's redraws rather than every line until its output slows. If that is ever a problem, the only cure tmux offers is detaching and attaching again, which loses what the kept xterm is for.
- After a return, a pane that never pauses its output for 50 ms drops copies (OSC 52) until it does, because only a quiet PTY past a tmux command shows that nothing from before the return is left. tmux exposes no count of what it still holds for a client that would allow better.
- Measured in headless Chromium on Linux with the DOM renderer only. Not run: WebKitGTK (the desktop app), Safari, Firefox, macOS, a slower machine, and a background tab under Chrome's intensive throttling (after 5 minutes hidden), where a paused terminal's trickle (1 KiB a second) still has to be parsed.

### Small correctness fixes

Each *read in code*; each rare, each small.

| Where | What | Fix |
|-------|------|-----|
| `cli.py` (`service clients`, `token --revoke-clients`) | `clients.json` has no cross-process lock; a revoke during a renewal could drop one write | The same `flock` as `registry.py` |
| `service/v3/common/auth.py` | `ClientStore` changes `_clients` on threadpool threads (`require_client` is sync) without a lock: "dictionary changed size" for one request | A lock around `_clients` |
| `harnesses/base.py:159` | `--model` goes into the shell command unquoted. Harmless today (only code sets it), injection if it ever came from a scenario or brief | `shlex.quote` |
| `plugins/dialogue/model.py:82` | `meta.json` is written with `write_text` by the runner and the service; the Dialogues feature can read half a file | `jsonfile.write_json_atomic` |
| `plugins/dialogue/model.py:144` | `DialogueMeta.load` falls back to the glob `*{id}`; a short id could match another dialogue | Require exactly one match |
| `history.past_sessions` | `GET /history` writes to the registry (agent IDs it resolves), a side effect in a GET | Move the write into the history scan |
| `ui/src/store.ts` | `act`, `loadHistory` and `resumeHistory` aren't tied to a connect attempt: a late reply can land on another service after a switch | Capture the connection id before the await; drop the result if it changed |
| `ui/src/platform/tauri.ts:89` | `token_set` (keychain) is fire-and-forget, so a new `issuedAt` can pair with an old token and sign the app out | Await the write |
| `ui/src/terminal/TerminalView.tsx` | A 401 on the terminal ticket leaves the tab on "connecting" | Show "signed out" in the tab |
| `service/v3/common/plugins.py` (`_supervise`) | A plugin whose background task raises once stays off until a restart. *Proven*: Memory, when the disk is full as the service starts | Retry with a growing wait after an `OSError` |
| `cli.py` (`service status`) | It always asks port 9775, so a service on another port is not found, and one of another `AGENTOP_HOME` on 9775 is asked instead. *Proven* | Ask the port of this data folder's config, or say which address was asked |
| `desktop/src-tauri/tauri.conf.json:23` | `img-src 'self' data:` may block external Markdown images in the viewer (not checked whether it applies to the service's page) | Check, then allow `https:` images or proxy them |

### Plugins: say what isolation means

*Read in code.* `register` and event handlers run under `wait_for(to_thread(...))`; a timeout leaves the thread running and holding a worker. `api.task` coroutines and async plugin routes run on the event loop, so a blocking call there stalls the whole service, though the `service/v3/common/plugins.py` docstring says nothing a plugin does can block the loop for long. Re-import clears `sys.modules`, while a timed-out `register` thread keeps running against the old module.

- Fix: call it "fault isolation" in the docstring and [0_12_00_plugins.md](0_12_00_plugins.md#what-registerapi-gets), or run plugin tasks off the loop.

### Features and Memory navigation

From [0_10_ui.md](0_10_ui.md) and [0_12_03_memory.md 6](0_12_03_memory.md#6-the-memory-feature):

- The feature in the URL (`/sessions`, `/dialogues/<id>`), for the back button, deep links and reloading in place.
- A badge on a feature in the feature nav when something there needs attention.
- One call, `navigate(feature, selection)`, for jumps between features; with it, Resume from a Memory conversation, and jumping from a Sessions or History row to its conversation.

## P3

### Sign-in and security

- **A failed start still quotes the pane.** Its evidence keeps the last 15 lines, redacted line by line ([0_04_sessions.md 6.3](0_04_sessions.md#63-evidence)), and tmux joins only the lines it wrapped itself: part of a long secret a tool wrapped in its own drawing could stay readable in the session's and Relay's records, status and the app. *Not reproduced*; found while health evidence stopped quoting screens ([7.4](0_04_sessions.md#74-what-evidence-says)).
- **Single-use pairing codes**, so the service token never leaves the machine. `agentop service pair` prints a short code (`K7QF-2M9X`), typed into the sign-in form instead of the token; once, 10 minutes. A setting turns the service token off for `POST /api/v3/auth` (it can't be "loopback only": behind a proxy every request is from `127.0.0.1`). The CLI and desktop app would sign in by writing a code into `~/.agentop/state/`. Downside: every new browser, and every sign-in after 12 hours unused, needs a code from a shell. Email code ([0_12_00_plugins.md](0_12_00_plugins.md#email-code-email-code)) already covers most of the phone case; approving a device from one already signed in would be another login plugin.
- **Rotate the service token by itself.** Today only `agentop service token --rotate` does.
- **Close the plain HTTP path** to the devhost, `http://proxy-host:7700/agentop/` (the ops repo's nginx). It has no authentication and carries the token in the clear; the HTTPS address replaces it.

### Features

- **Relay**: the open questions in [0_13_01_relay.md 13](0_13_01_relay.md#13-open-questions): judging transcripts beyond the counted metrics and a trend for them, the blind comparison, and further project types. Give `plugins/relay/progress.py`'s reading of old track layouts direct tests again.
- **Relay's passes over large states** ([0_13_01_relay.md 9](0_13_01_relay.md#9-records-and-guidance-files)): unchanged state is no longer decoded, but each pass still unpacks a copy, compares the whole state with it about ten times, and walks every record. A closed project is still decoded on every pass: keeping it would cost memory for every closed project, and skipping its pass would miss usage that arrives late. A schema-2 save still writes the whole file.
- **Relay's model choice** ([0_13_01_relay.md 7.9](0_13_01_relay.md#79-how-a-model-is-recommended)) compares one model per tool, the first listed for the tier, and past Workers by tier alone. Fox's `stop-worker` does not say whether the Worker or something else was the cause. A reason on `give-up` and `stop-worker` would let more Workers count.
- **An agent out of quota looks busy** in the session list: Codex sends no Stop hook when it hits its usage limit, so the session's state stays `working`, and Relay holds messages to such a Fox or Paxton until someone prompts it. Relay's health does show and report it ([0_13_01_relay.md 6.2](0_13_01_relay.md#62-worker-health)); the session list could use the same classifier.
- **Agent screens not captured for real** ([0_04_sessions.md 7.3](0_04_sessions.md#73-reading-a-screen)): Antigravity's trust, approval and expired sign-in, Codex's plan question, Claude Code's "Trust this repository?", and every tool on macOS. Replace the synthetic ones in `test_screens.py` when a capture can be had.
- **Phone header overflows while an update is offered**: at 430 px, with a long service name and "New commits on main" shown, the header controls overlap and the area toggles can't be used (`header.spec.ts` and `area-toggles.spec.ts` phone cases fail if the service is let see a newer commit). *Proven* in the browser tests.
- **One service saved under two addresses is listed twice** in Relay's Overview, each row with its address, and the two rows of one question can change places. One answer clears both. *Proven*. The service's `service` id would tell they are one.
- **`history_window` does nothing**: History has no age limit, but the setting is still read into `Config` (`service/v3/common/instance.py`) and tested. Remove it.
- A merged session list across services, and a window per service (client-only; a non-goal in [design 2.2](0_00_design.md#22-non-goals) for now).
- An offline app shell for the web app, so it survives its service stopping.
- Colour in the File viewer's diff view.
- **Default models** ([0_04_sessions.md](0_04_sessions.md#3-default-models)): apply them when a start names no model; show Claude's and Antigravity's quota in the app (Relay reads it at a hire; `quotas()` shows only Codex's record).
- **Antigravity status from its hooks** ([0_12_05_attention.md](0_12_05_attention.md)). Its status comes from the screen for now, so done is 4 to 6 seconds late and an approval prompt looks like done. Its docs (read 2026-12-07, agy 1.5.25, nothing tested) list hooks, which could write the same events file through `cli_hook.py`:
  - Map `SessionStart` to idle, `PreInvocation` and `PostToolUse` to working, and `Stop` to done only with `fullyIdle: true`, since a background command may still run. Leave out `PreToolUse`: its reply decides whether the tool runs. No event covers approval prompts, so the screen stays for those and as the fallback.
  - There is no flag for hooks: they go in `~/.gemini/config/hooks.json`, a project's `.agents/hooks.json` or an agy plugin, so they also run in sessions agentop didn't start. Pass the events file in an environment variable, and do nothing without it. Writing to the user's agy config needs the owner's OK.
  - The fields are camelCase (`hookEventName`, `conversationId`), and agy expects a JSON reply on stdout.
  - Check first, in isolation: that the variable reaches the hook, `fullyIdle` during a background command, and what a failing hook does.
- Memory: once recall misses have been noted for a while, read `plugins/memory/recall.jsonl` and decide on hybrid search with embeddings ([0_12_03_memory.md 9](0_12_03_memory.md#9-how-other-agents-remember-and-whether-keyword-search-is-enough)).

### Platforms and install

- Signing and notarizing the macOS app (removes the Open Anyway step).
- A Windows desktop app, running the service in WSL.
- macOS hosts without the desktop app: `LaunchdManager` ([design 7.1](0_00_design.md#71-servicemanager)).
- **A wheel has no web app**: `webdist/` is outside the package, so a service installed from one serves the API and answers 404 at `/`. *Proven*. Installing from a checkout, as documented, works.
- Non-git install kinds for `agentop service update`.
- Not decided: whether the desktop setup should also ask each agent tool to run `agentop --version` (slow, and costs a model call).

## To check by hand

Not code: runs that need a real PC, display, or second machine. The cases are in [8_manual-tests.md](8_manual-tests.md).

| What | Decides | Cases |
|------|---------|-------|
| Terminal in the desktop webview (was spike S1): WebGL vs DOM vs ghostty-web, a real Claude session, a `yes` flood, resize during output, Japanese IME, CJK width, emoji; Chromium as the baseline | The Linux desktop renderer default, and whether xterm.js stays | C2–C6, H8 |
| Desktop networking (S2): from the `http://127.0.0.1` page, reach loopback, plain `http://` and `https://` on another machine | Whether WebKitGTK needs the plugin fallback | H5 |
| tmux mouse and clipboard (S3): wheel scrollback, mouse to agents, OSC 52, Shift+drag | [Design D3](0_00_design.md#15-decisions) (`mouse on`) | D1–D4 |
| Browser reachability (S4), in Chrome and Firefox, the table in [design 3.2](0_00_design.md#32-connecting-to-services) | The guidance in Connect to a service | B5–B11 |
| Desktop updater end to end: an installed app finds and installs a newer release, sessions survive | That self-update works | H10–H12 |
| The updater signing key (`~/.tauri/agentop-desktop.key`) is backed up somewhere besides the machine that made it. The repository secret is set | Losing it means reinstalling every app by hand | — |
| Update on the real devhost install from the panel, and a commit that fails to start | That rollback works in production | G4, G5 |

## Declined or on hold

Kept so they aren't proposed again.

- **`agentop send` idle check and delivery confirmation** (review 1.2): on hold since 2026-11-18; the owner doesn't see sending into a busy session as a problem. A visible record of handoffs, built from the `[agentop send from …]` prompts Memory already indexes, was part of the same suggestion.
- **The handoff plugin** (queue, idle-only delivery, audit log, Handoffs view, cross-host handoff): dropped 2026-11-13 ([design D9](0_00_design.md#15-decisions)).
- Deliberate, with their residual risk in [0_06_security.md](0_06_security.md): open CORS with no `Origin` or `Host` allowlist, the global service-token lockout, `/fs/dirs` browsing the whole filesystem, skip-permissions agents.
