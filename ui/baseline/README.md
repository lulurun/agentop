# Default appearance baseline

Screenshots and computed styles of the built app, to show that a refactor left Default unchanged. Tooling only: nothing here is built or shipped.

## Rerun

From `ui/`, with Playwright's Chromium, tmux and Python available as for `npm run e2e`:

```bash
npm ci && npm run build
BASELINE_OUT=/tmp/baseline-new npx playwright test -c baseline/playwright.config.ts
node baseline/compare.mjs <expected-dir> /tmp/baseline-new
node baseline/probe.mjs /tmp/probe.json      # fonts and images under the app's CSP
```

Each of the six tests (dark and light at 1360x820, 820x1000, 390x844) starts its own service with fake agent tools on a private tmux socket. No live model or outside service is used.

## What is compared

- `<scheme>-<WxH>/<scene>.png`: the screenshot.
- `<scene>.json`: every visible element's computed styles with `::before`/`::after`, its box, and all CSS custom properties. Select scenes also hold the option inventory.
- `scenes.json`: the scene list, browser version and the tab-close hit test.

**Threshold:** JSON files must be identical. In images no pixel may differ by more than 2/255 in any channel. Two runs of the same build differ by at most that, in a few dozen antialiased edge pixels. `--tolerance=0` shows them.

**Masks:** none. Values that change between runs are fixed at the source or rewritten in the page's text before capture:

| Rewritten | Why it changes |
|---|---|
| temporary folder name, launch script name, tmux session suffix | random per run |
| version and commit | per checkout |
| clock times, dates, durations, "ago" | today's date and test speed |
| memory size, process id, latency | the host |

tmux's status line is switched off (host name and date), animations and the caret are disabled, and terminals use the DOM renderer.

A rewrite hides a change in that text only. Text styles and boxes are still compared.

## Limits

- Chromium only. Fonts are the host's fallbacks plus the bundled ones, so compare runs from one machine.
- `sel-*-open.png` shows Chromium's own popup, which is no evidence for other engines; the option inventory is the portable record.
- Disabled select scenes set the attribute by hand where the app has no reachable disabled state; the scene's note says so.
- Memory shows its empty state: no conversation index sweep runs during a capture.
- Not captured: WebGL terminal, forced colors, real touch devices, WebKit, Firefox.
