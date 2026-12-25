import { expect, test, type Page, type WebSocket } from "@playwright/test";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

const services: Service[] = [];
test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

// The service's paused read (terminal.py) and the app's pause delay (transport.ts).
const PAUSED_BYTES_PER_SECOND = 1024;
const PAUSE_DELAY_MS = 500;

// Floods coloured lines with wide characters until $HOME/stop, then hides the cursor, makes it a bar
// and draws a full-screen program on the alternate screen until $HOME/leave, then echoes lines.
const PROGRAM = String.raw`
import os, sys, time
home, out, i = os.environ["HOME"], sys.stdout.buffer, 0
while not os.path.exists(home + "/stop"):
    i += 1
    out.write(("\x1b[3%dmline %d \u65e5\u672c\u8a9e \U0001f389 %s\x1b[0m\n" % (i % 8, i, "-" * 50)).encode() * 50)
    out.flush()
    time.sleep(0.005)
out.write(b"\x1b[?25l\x1b[5 q\x1b[?1049h\x1b[H\x1b[2J")
for r in range(8):
    out.write(("\x1b[%d;3H\x1b[4%dm\x1b[30m program row %d \u6f22\u5b57 \x1b[0m" % (r + 2, r % 8, r)).encode())
out.write(("\x1b[12;3Hprogram after %d lines" % i).encode())
out.flush()
open(home + "/drawn", "w").close()
while not os.path.exists(home + "/leave"):
    time.sleep(0.05)
out.write(b"\x1b[?1049l\x1b[?25h\r\nback from the program\r\n")
out.flush()
for line in sys.stdin:
    out.write(("got: " + line).encode())
    out.flush()
`;

function program(s: Service) {
  const claude = join(s.root, "bin", "claude");
  writeFileSync(join(s.root, "program.py"), PROGRAM);
  // It says it is ready as the fake agent does, then runs the program.
  writeFileSync(claude, readFileSync(claude, "utf8").replace("while read line;",
    'case "$(basename "$PWD")" in program) sleep 1; exec python3 "$HOME/program.py" ;; esac\nwhile read line;'));
}

const shown = (page: Page) => page.locator(".workbench:not([hidden]) .tab-pane:not([hidden])").getByTestId("terminal");
const rows = (page: Page) => shown(page).locator(".xterm-rows > div").evaluateAll((divs) => divs.map((div) => (div.textContent ?? "").replace(/\u00a0/g, " ").trimEnd()));

async function select(page: Page, name: string) {
  await page.getByRole("navigation", { name: "Sessions" }).getByRole("button", { name }).click();
  await expect(page.getByRole("tab", { name, selected: true })).toBeVisible();
}

/** Bytes received and frames sent by each terminal socket, by session name. */
function sockets(page: Page) {
  const bySession = new Map<string, { received: number; sent: string[]; controls: string[]; text: string; socket: WebSocket }>();
  page.on("websocket", (socket) => {
    const match = /sessions\/([^/]+)\/terminal/.exec(socket.url());
    if (!match) return;
    const entry = { received: 0, sent: [] as string[], controls: [] as string[], text: "", socket };
    bySession.set(decodeURIComponent(match[1]), entry);
    socket.on("framereceived", ({ payload }) => {
      entry.received += typeof payload === "string" ? payload.length : payload.byteLength;
      if (typeof payload === "string") entry.controls.push(payload);
      entry.text = (entry.text + (typeof payload === "string" ? payload : payload.toString("latin1"))).slice(-200_000);
    });
    socket.on("framesent", ({ payload }) => { entry.sent.push(typeof payload === "string" ? payload : `BIN:${payload.toString("latin1")}`); });
  });
  return (prefix: string) => [...bySession].find(([id]) => id.startsWith(prefix))?.[1];
}

const sessionId = (s: Service, prefix: string) => s.tmux("list-sessions", "-F", "#{session_name}").split("\n").find((name) => name.startsWith(prefix))!;
const clientsOf = (s: Service, id: string) => s.tmux("list-clients", "-t", `=${id}`, "-F", "#{client_tty} #{client_width} #{client_height}").trim().split("\n").filter(Boolean)
  .map((line) => { const [tty, cols, rows] = line.split(" "); return { tty, cols: Number(cols), rows: Number(rows) }; });

test("a hidden terminal under sustained output gets a bounded trickle, and returns to tmux's screen, modes and size with no stale copy", async ({ page, context }) => {
  test.setTimeout(120_000);
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.addInitScript(() => {
    localStorage.setItem("agentop.input.mode", "terminal");
    localStorage.setItem("agentop.renderer", "dom");
  });
  const s = new Service("hidden-output");
  services.push(s);
  program(s);
  await s.start();
  const socketOf = sockets(page);
  await page.goto(s.signedInUrl);
  for (const name of ["quiet", "program"]) {
    mkdirSync(join(s.root, name));
    await startSessionFromForm(page, { cwd: join(s.root, name), name, wait: false });
    await expect(page.locator(".tab-pane:not([hidden]) .terminal[data-status=live]")).toBeVisible({ timeout: 15_000 });
  }
  await expect(shown(page)).toContainText("line ", { timeout: 15_000 });
  const id = sessionId(s, "program");
  const flood = socketOf("program")!;
  const [own] = clientsOf(s, id);
  const lockedBefore = await page.locator(".workbench:not([hidden]) .tab-pane:not([hidden]) div.terminal[data-status]").getAttribute("data-locked");
  const sizes = () => flood.sent.filter((frame) => !frame.startsWith("BIN:")).map((frame) => JSON.parse(frame)).filter((frame) => frame.type === "resize");

  await select(page, "quiet");
  await expect(shown(page)).toContainText("fake agent ready", { timeout: 15_000 });
  await page.waitForTimeout(PAUSE_DELAY_MS + 1000);
  expect(flood.sent).toContain(JSON.stringify({ type: "pause" }));
  const lastLine = () => Math.max(0, ...s.tmux("capture-pane", "-p", "-t", `=${id}:`).split("\n").map((line) => Number(/line (\d+)/.exec(line)?.[1] ?? 0)));
  const before = { received: flood.received, lastLine: lastLine(), at: Date.now(), resizes: sizes().length };
  await page.waitForTimeout(5000);
  const seconds = (Date.now() - before.at) / 1000;
  // The pane went on writing, and the page got no more than the service's paused trickle.
  expect(lastLine()).toBeGreaterThan(before.lastLine);
  expect(flood.received - before.received).toBeLessThanOrEqual((seconds + 2) * PAUSED_BYTES_PER_SECOND);

  // While hidden: the page is resized, another client takes the window's size, the scheme changes,
  // and the program switches to the alternate screen and changes the cursor; tmux copies twice.
  await page.setViewportSize({ width: 1200, height: 760 });
  const other = s.track(spawn("python3", ["-c", "import os, pty, sys; os.environ['TERM'] = 'xterm-256color'; pid, fd = pty.fork()\n"
    + "if pid == 0: os.execvp('tmux', ['tmux', '-L', sys.argv[1], 'attach', '-t', '=' + sys.argv[2]])\n"
    + "import fcntl, struct, termios; fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 20, 70, 0, 0)); os.kill(pid, 28)\n"
    + "while True:\n  try: os.read(fd, 65536)\n  except OSError: break", s.socket, id], { env: { ...process.env, HOME: s.root, TMUX: "" } }));
  await expect.poll(() => clientsOf(s, id).length).toBe(2);
  await expect.poll(() => s.tmux("display-message", "-p", "-t", `=${id}:`, "#{window_width}x#{window_height}").trim()).toBe("70x19");
  await page.emulateMedia({ colorScheme: "light" });
  writeFileSync(join(s.root, "stop"), "");
  await expect.poll(() => existsSync(join(s.root, "drawn")), { timeout: 15_000 }).toBe(true);
  await page.evaluate(() => navigator.clipboard.writeText("before"));
  s.tmux("set-buffer", "-w", "-t", own.tty, "-b", "hidden", "copied while hidden");
  expect(sizes().length).toBe(before.resizes);

  const returned = Date.now();
  await select(page, "program");
  const pane = () => s.tmux("capture-pane", "-p", "-t", `=${id}:`).split("\n").map((line) => line.trimEnd());
  const matches = async () => {
    const screen = await rows(page);
    return pane().every((line, i) => (screen[i] ?? "").startsWith(line));
  };
  await expect.poll(matches, { timeout: 10_000 }).toBe(true);
  const caughtUp = Date.now() - returned;
  test.info().annotations.push({ type: "catch-up ms", description: String(caughtUp) });
  console.log(`catch-up after return: ${caughtUp} ms`);
  await expect(shown(page)).toContainText("program after");
  await expect(shown(page).locator(".xterm-cursor")).toHaveCount(0);
  // Its size: one resize on return, for the pane it now fills, which tmux's client took.
  await expect.poll(() => sizes().length).toBe(before.resizes + 1);
  const size = sizes().at(-1);
  await expect.poll(() => clientsOf(s, id).find((client) => client.tty === own.tty)).toMatchObject({ cols: size.cols, rows: size.rows });

  await page.waitForTimeout(1000);
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("before");
  s.tmux("set-buffer", "-w", "-t", own.tty, "-b", "shown", "copied after return");
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe("copied after return");

  other.kill();
  writeFileSync(join(s.root, "leave"), "");
  await expect(shown(page)).toContainText("back from the program");
  await expect.poll(matches).toBe(true);
  // The cursor as a new attach draws it, and the lock the pane had (its session counts as failed) holds.
  const cursor = () => shown(page).locator(".xterm-cursor").evaluateAll((cells) => cells.map((cell) => cell.className));
  const kept = await cursor();
  expect(kept).toHaveLength(1);
  const locked = () => page.locator(".workbench:not([hidden]) .tab-pane:not([hidden]) div.terminal[data-status]").getAttribute("data-locked");
  expect(await locked()).toBe(lockedBefore);

  // Typed at once into a terminal that was paused while hidden.
  await select(page, "quiet");
  await shown(page).locator(".xterm-helper-textarea").focus();
  await page.keyboard.type("typed right after return\n");
  await expect(shown(page)).toContainText("got: typed right after return");

  await page.reload();
  await select(page, "program");
  await expect.poll(matches).toBe(true);
  await expect.poll(cursor).toEqual(kept);
});

test("a copy tmux held back while the terminal was hidden is dropped in the catch-up, and one after it is kept", async ({ page, context }) => {
  test.setTimeout(90_000);
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.addInitScript(() => {
    localStorage.setItem("agentop.input.mode", "terminal");
    localStorage.setItem("agentop.renderer", "dom");
  });
  const s = new Service("hidden-copy");
  services.push(s);
  await s.start();
  const socketOf = sockets(page);
  await page.goto(s.signedInUrl);
  for (const name of ["copier", "other"]) {
    mkdirSync(join(s.root, name));
    await startSessionFromForm(page, { cwd: join(s.root, name), name });
  }
  const id = sessionId(s, "copier");
  const [own] = clientsOf(s, id);
  const copier = socketOf("copier")!;
  await select(page, "copier");
  await select(page, "other");
  await page.waitForTimeout(PAUSE_DELAY_MS + 500);
  await page.evaluate(() => navigator.clipboard.writeText("before"));
  // A burst fills the paused PTY, and the copy waits behind it in tmux.
  for (let i = 0; i < 6; i++) s.tmux("send-keys", "-t", `=${id}:`, "-l", `${"0123456789".repeat(300)}\n`);
  await page.waitForTimeout(300);
  s.tmux("set-buffer", "-w", "-t", own.tty, "-b", "held", "held back");
  const mark = copier.text.length;
  await select(page, "copier");
  await expect.poll(() => copier.text.slice(mark).includes("\x1b]52;")).toBe(true);
  await page.waitForTimeout(1000);
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("before");
  s.tmux("set-buffer", "-w", "-t", own.tty, "-b", "after", "after return");
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe("after return");
});

test("a page in the background pauses even its shown terminal, and resumes it when it comes back", async ({ page }) => {
  test.setTimeout(90_000);
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
  const s = new Service("hidden-page");
  services.push(s);
  program(s);
  await s.start();
  const socketOf = sockets(page);
  await page.goto(s.signedInUrl);
  mkdirSync(join(s.root, "program"));
  await startSessionFromForm(page, { cwd: join(s.root, "program"), name: "program", wait: false });
  await expect(shown(page)).toContainText("line ", { timeout: 15_000 });
  const flood = socketOf("program")!;
  const visibility = (state: string) => page.evaluate((state) => {
    Object.defineProperty(document, "visibilityState", { value: state, configurable: true });
    document.dispatchEvent(new Event("visibilitychange"));
  }, state);
  await visibility("hidden");
  await page.waitForTimeout(PAUSE_DELAY_MS + 1000);
  const before = { received: flood.received, at: Date.now() };
  await page.waitForTimeout(4000);
  expect(flood.received - before.received).toBeLessThanOrEqual(((Date.now() - before.at) / 1000 + 2) * PAUSED_BYTES_PER_SECOND);
  const last = async () => Math.max(0, ...(await rows(page)).map((row) => Number(/line (\d+)/.exec(row)?.[1] ?? 0)));
  const hidden = await last();
  await visibility("visible");
  // Still flooding, it shows tmux's redraws of a client that fell behind, several a second, until the flood eases.
  const screens = new Set<number>();
  const started = Date.now();
  while (Date.now() - started < 3000) {
    screens.add(await last());
    await page.waitForTimeout(50);
  }
  console.log(`screens in 3 s after the page came back, still flooding: ${screens.size}`);
  expect(Math.min(...[...screens].filter((n) => n > hidden))).toBeLessThan(Infinity);
  expect(screens.size).toBeGreaterThan(5);
});

test("an older service that offers no pause keeps sending a hidden terminal everything, as before", async ({ page }) => {
  test.setTimeout(90_000);
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
  // An older service's ready frame has no output_protocol.
  await page.routeWebSocket(/\/terminal/, (ws) => {
    const server = ws.connectToServer();
    server.onMessage((message) => ws.send(typeof message === "string" ? message.replace(',"output_protocol":1', "").replace(', "output_protocol": 1', "") : message));
    ws.onMessage((message) => server.send(message));
  });
  const s = new Service("hidden-older");
  services.push(s);
  program(s);
  await s.start();
  await page.goto(s.signedInUrl);
  for (const name of ["program", "quiet"]) {
    mkdirSync(join(s.root, name));
    await startSessionFromForm(page, { cwd: join(s.root, name), name, wait: false });
    await expect(page.locator(".tab-pane:not([hidden]) .terminal[data-status=live]")).toBeVisible({ timeout: 15_000 });
  }
  await expect(shown(page)).toContainText("fake agent ready", { timeout: 15_000 });
  const id = sessionId(s, "program");
  const [own] = clientsOf(s, id);
  const written = () => Number(s.tmux("list-clients", "-t", `=${id}`, "-F", "#{client_tty} #{client_written}").split("\n").find((line) => line.startsWith(own.tty))!.split(" ")[1]);
  await page.waitForTimeout(PAUSE_DELAY_MS + 1000);
  const before = written();
  await page.waitForTimeout(3000);
  expect(written() - before).toBeGreaterThan(1 << 20);
});
