/**
 * Typing latency and page, service and tmux cost with hidden panes under sustained output (M4A3).
 * Run: BENCH_HIDDEN=0|7 BENCH_FLOOD=plain|agent BENCH_OUT=file npx playwright test -c playwright.bench.config.ts
 */
import { chromium, test } from "@playwright/test";
import { appendFileSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "../e2e/service";
import { startSessionFromForm } from "../e2e/start";

const HIDDEN = Number(process.env.BENCH_HIDDEN ?? 7);
const FLOOD = process.env.BENCH_FLOOD ?? "agent";
const KEYS = Number(process.env.BENCH_KEYS ?? 150);
const WARMUP_MS = 5_000;
const KEY_INTERVAL_MS = 100;

// plain: a fast log, about 2 MB/s. agent: a 20-row block redrawn about 100 times a second with
// colours, cursor movement and wide characters, as an agent's live view does.
const FLOOD_PY = String.raw`
import sys, time
mode, out, i = sys.argv[1], sys.stdout.buffer, 0
while mode == "quiet":
    time.sleep(3600)
while True:
    i += 1
    if mode == "plain":
        out.write(b"".join(b"%d build step %d: compiling module_%d.c ... ok %s\n" % (i, j, j * 7, b"x" * 40) for j in range(200)))
        out.flush()
        time.sleep(0.01)
    else:
        s = "\x1b[H\x1b[2K\x1b[38;5;%dm\u280b working %d\x1b[0m \u65e5\u672c\u8a9e \U0001f389\r\n" % (i % 256, i)
        for r in range(20):
            s += "\x1b[%d;1H\x1b[2K\x1b[3%dm row %d %s \u6f22\u5b57\x1b[0m" % (r + 3, r % 8, r, "\u2588" * ((i + r) % 40))
        out.write(s.encode())
        out.flush()
        time.sleep(0.01)
`;

function processTree(root: number): number[] {
  const children = new Map<number, number[]>();
  for (const entry of readdirSync("/proc")) {
    const pid = Number(entry);
    if (!pid) continue;
    try {
      const ppid = Number(readFileSync(`/proc/${pid}/stat`, "utf8").split(") ")[1].split(" ")[1]);
      children.set(ppid, [...(children.get(ppid) ?? []), pid]);
    } catch {
      // Gone.
    }
  }
  const all = [root];
  for (let i = 0; i < all.length; i++) all.push(...(children.get(all[i]) ?? []));
  return all;
}

/** CPU seconds and RSS bytes of these processes now. */
function usage(pids: number[]) {
  let cpu = 0;
  let rss = 0;
  for (const pid of pids) {
    try {
      const fields = readFileSync(`/proc/${pid}/stat`, "utf8").split(") ")[1].split(" ");
      cpu += (Number(fields[11]) + Number(fields[12])) / 100;
      rss += Number(/VmRSS:\s+(\d+)/.exec(readFileSync(`/proc/${pid}/status`, "utf8"))?.[1] ?? 0) * 1024;
    } catch {
      // Gone.
    }
  }
  return { cpu, rss };
}

const quantile = (sorted: number[], q: number) => sorted[Math.min(sorted.length - 1, Math.floor(q * sorted.length))];

test("typing beside hidden panes under sustained output", async () => {
  test.setTimeout(240_000);
  const server = await chromium.launchServer({ headless: true });
  const browser = await chromium.connect(server.wsEndpoint());
  const s = new Service("bench");
  try {
    const claude = join(s.root, "bin", "claude");
    writeFileSync(join(s.root, "flood.py"), FLOOD_PY);
    // A flood session says it is ready like the fake agent, then floods.
    writeFileSync(claude, readFileSync(claude, "utf8").replace("while read line;",
      'case "$(basename "$PWD")" in flood-*) sleep 2; exec python3 "$HOME/flood.py" "${PWD##*-}" ;; esac\nwhile read line;'));
    await s.start();
    const page = await browser.newPage({ viewport: { width: 1360, height: 820 } });
    await page.addInitScript(() => {
      localStorage.setItem("agentop.input.mode", "terminal");
      localStorage.setItem("agentop.renderer", "dom");
      const tasks = { count: 0, total: 0 };
      new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) { tasks.count++; tasks.total += entry.duration; }
      }).observe({ type: "longtask", buffered: true });
      Object.assign(window, { __longTasks: tasks });
    });
    let received = 0;
    page.on("websocket", (socket) => {
      if (!/terminal/.test(socket.url())) return;
      socket.on("framereceived", ({ payload }) => { received += typeof payload === "string" ? payload.length : payload.byteLength; });
    });
    await page.goto(s.signedInUrl);
    for (let i = 0; i < HIDDEN; i++) {
      const cwd = join(s.root, `flood-${i}-${FLOOD}`);
      mkdirSync(cwd);
      await startSessionFromForm(page, { cwd, name: `flood${i}`, wait: false });
      await page.locator(".tab-pane:not([hidden]) .terminal[data-status=live]").waitFor();
    }
    const cwd = join(s.root, "typed");
    mkdirSync(cwd);
    await startSessionFromForm(page, { cwd, name: "typed" });
    const clients = s.tmux("list-clients", "-F", "#{client_pid}").trim().split("\n").filter(Boolean).length;
    if (clients !== HIDDEN + 1) throw new Error(`expected ${HIDDEN + 1} tmux clients, found ${clients}`);
    await page.locator(".tab-pane:not([hidden]) [data-testid=terminal]").click();
    await page.waitForTimeout(WARMUP_MS);

    const cdp = await page.context().newCDPSession(page);
    await cdp.send("Performance.enable");
    const metrics = async () => Object.fromEntries((await cdp.send("Performance.getMetrics")).metrics.map((m) => [m.name, m.value]));
    const tmuxPid = Number(s.tmux("display-message", "-p", "#{pid}").trim());
    const groups = { browser: processTree(server.process().pid!), service: [s.process!.pid!], tmux: [tmuxPid] };
    const before = { metrics: await metrics(), tasks: await page.evaluate(() => ({ ...(window as never as { __longTasks: object }).__longTasks })),
      usage: Object.fromEntries(Object.entries(groups).map(([k, v]) => [k, usage(v)])), received, at: Date.now() };

    const latencies: number[] = [];
    let line = "";
    for (let i = 0; i < KEYS; i++) {
      const started = Date.now();
      if (line.length === 30) {
        await page.keyboard.press("Enter");
        line = "";
        await page.waitForTimeout(KEY_INTERVAL_MS);
      }
      const key = "abcdefghijklmnopqrstuvwxyz"[i % 26];
      line += key;
      await page.evaluate((expected) => {
        const rows = document.querySelector(".workbench:not([hidden]) .tab-pane:not([hidden]) [data-testid=terminal] .xterm-rows")!;
        const state = window as never as { __done: Promise<number> };
        state.__done = new Promise<number>((resolve) => {
          let t0 = 0;
          const keydown = () => { t0 = performance.now(); };
          document.addEventListener("keydown", keydown, { capture: true, once: true });
          const observer = new MutationObserver(() => {
            if (t0 && rows.textContent!.includes(expected)) { observer.disconnect(); resolve(performance.now() - t0); }
          });
          observer.observe(rows, { childList: true, subtree: true, characterData: true });
          setTimeout(() => { observer.disconnect(); resolve(-1); }, 5_000);
        });
      }, line);
      await page.keyboard.type(key);
      const latency = await page.evaluate(() => (window as never as { __done: Promise<number> }).__done);
      if (latency >= 0) latencies.push(latency);
      const left = KEY_INTERVAL_MS - (Date.now() - started);
      if (left > 0) await page.waitForTimeout(left);
    }

    const after = { metrics: await metrics(), tasks: await page.evaluate(() => ({ ...(window as never as { __longTasks: object }).__longTasks })),
      usage: Object.fromEntries(Object.entries(groups).map(([k, v]) => [k, usage(v)])), received, at: Date.now() };
    const seconds = (after.at - before.at) / 1000;
    const sorted = [...latencies].sort((a, b) => a - b);
    const percent = (group: keyof typeof groups) => +((after.usage[group].cpu - before.usage[group].cpu) / seconds * 100).toFixed(1);
    const mb = (bytes: number) => +(bytes / 2 ** 20).toFixed(1);
    const tasks = (t: unknown) => t as { count: number; total: number };
    const result = {
      label: process.env.BENCH_LABEL ?? "", hidden: HIDDEN, flood: FLOOD, seconds: +seconds.toFixed(1),
      keys: latencies.length, lost: KEYS - latencies.length,
      latency_ms: { median: +quantile(sorted, 0.5).toFixed(1), p95: +quantile(sorted, 0.95).toFixed(1), max: +sorted[sorted.length - 1].toFixed(1) },
      main_thread_busy_percent: +((after.metrics.TaskDuration - before.metrics.TaskDuration) / seconds * 100).toFixed(1),
      long_tasks: { count: tasks(after.tasks).count - tasks(before.tasks).count, ms: Math.round(tasks(after.tasks).total - tasks(before.tasks).total) },
      cpu_percent: { browser: percent("browser"), service: percent("service"), tmux: percent("tmux") },
      terminal_mb_received_per_s: +((after.received - before.received) / seconds / 2 ** 20).toFixed(2),
      memory_mb: {
        js_heap: [mb(before.metrics.JSHeapUsedSize), mb(after.metrics.JSHeapUsedSize)],
        browser_rss: [mb(before.usage.browser.rss), mb(after.usage.browser.rss)],
        service_rss: [mb(before.usage.service.rss), mb(after.usage.service.rss)],
        tmux_rss: [mb(before.usage.tmux.rss), mb(after.usage.tmux.rss)],
      },
    };
    console.log(JSON.stringify(result));
    if (process.env.BENCH_OUT) appendFileSync(process.env.BENCH_OUT, JSON.stringify(result) + "\n");
  } finally {
    await s.dispose();
    await browser.close();
    await server.close();
  }
});
