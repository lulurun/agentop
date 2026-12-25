import { execFileSync, spawn, spawnSync, type ChildProcess } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import { makeRoot, wipe } from "./leftovers";

// What the service's harness catalogue reads: Codex's `debug models` and Claude's initialize response.
const CODEX_MODELS = JSON.stringify({
  models: [
    { slug: "gpt-6-luna", display_name: "GPT-6-Luna", description: "Fastest and cheapest", priority: 3 },
    { slug: "gpt-6.1-terra", display_name: "GPT-6.1-Terra", description: "Everyday work", priority: 2 },
    { slug: "gpt-6.2-sol", display_name: "GPT-6.2-Sol", description: "Most capable, for complex work", priority: 1 },
    { slug: "gpt-fake-discovered", display_name: "GPT Fake Discovered", description: "Only in discovery", priority: 4 },
    { slug: "gpt-hidden", display_name: "GPT Hidden", visibility: "hide" },
  ],
});
const CLAUDE_MODELS = JSON.stringify({
  type: "control_response",
  response: {
    subtype: "success",
    request_id: "agentop-models",
    response: {
      models: [
        { value: "default", resolvedModel: "claude-sonnet-5-5", displayName: "Default" },
        { value: "haiku", resolvedModel: "claude-haiku-5-5", displayName: "Haiku 5.5", description: "Fastest for quick answers" },
        { value: "sonnet", resolvedModel: "claude-sonnet-5-5", displayName: "Sonnet 5.5", description: "Everyday tasks" },
        { value: "opus", resolvedModel: "claude-opus-5-5", displayName: "Opus 5.5", description: "Most capable, for complex work" },
        { value: "claude-fake-discovered", displayName: "Claude Fake Discovered", description: "Only in discovery" },
      ],
    },
  },
});

// Like Claude Code, it records its session ID by PID, so its transcript can be found.
// Discovery's calls answer and exit before that: they are no session.
const AGENT = `#!/bin/sh
case " $* " in
  " --version ") echo "fake-agent 1.0.0"; exit 0 ;;
  " debug models ") echo '${CODEX_MODELS}'; exit 0 ;;
  *" --input-format stream-json "*) read request; echo '${CLAUDE_MODELS}'; exit 0 ;;
esac
mkdir -p "$HOME/.claude/sessions" && echo "{\\"sessionId\\": \\"fake-$$\\"}" > "$HOME/.claude/sessions/$$.json"
echo "fake agent ready"
echo "shift+tab to cycle"
while read line; do echo "got: $line"; [ "$line" = /exit ] && exit 0; done
`;
// Installed, but the shell reports it missing, so the start fails at once.
const BROKEN = `#!/bin/sh
echo "agy: command not found"
`;

/** Stands in for systemd: asks for a restart or stop by leaving a file for the test. */
const SYSTEMCTL = (root: string) => `#!/bin/sh
case "$*" in
  *" show "*) echo LoadState=loaded; echo ActiveState=active; echo MainPID=$PPID ;;
  *is-active*) test -f ${root}/updating && echo active || echo inactive ;;
  *" restart "*) touch ${root}/restart ;;
  *" stop "*) touch ${root}/stop ;;
esac
`;
const SYSTEMD_RUN = (root: string) => `#!/bin/sh
touch ${root}/updating
`;

export const PYTHON = process.env.AGENTOP_E2E_PYTHON ?? `${process.env.HOME}/.pyenv/versions/3.13.9/bin/python`;

const RECORDING_AGENT = `#!${PYTHON}
import base64, json, os, sys, tty
from pathlib import Path

tty.setraw(0)
session_dir = Path.home() / ".claude/sessions"
session_dir.mkdir(parents=True, exist_ok=True)
(session_dir / f"{os.getpid()}.json").write_text(json.dumps({"sessionId": f"fake-{os.getpid()}"}))
output = Path.home() / f"terminal-{os.getpid()}.jsonl"
output.touch()
os.write(1, b"\\x1b[?2004hfake agent ready\\r\\nshift+tab to cycle\\r\\n")
pending = b""
with output.open("a", buffering=1) as log:
    while chunk := os.read(0, 4096):
        pending += chunk
        while b"\\x1b[201~\\r" in pending:
            frame, pending = pending.split(b"\\x1b[201~\\r", 1)
            log.write(json.dumps(base64.b64encode(frame + b"\\x1b[201~\\r").decode()) + "\\n")
`;

// Each worker process starts at its own random point below the ephemeral range, and skips a port something already listens on,
// so workers of one run and of concurrent runs (another Worker's, on this machine) do not meet on a port.
let nextPort = 12000 + Math.floor(Math.random() * 18000);
export function freePort(): number {
  for (;;) {
    const port = nextPort++;
    if (nextPort > 32000) nextPort = 12000;
    const probe = spawnSync(process.execPath, ["-e", `require("net").createServer().listen(${port},"127.0.0.1",()=>process.exit(0)).on("error",()=>process.exit(1))`]);
    if (probe.status === 0) return port;
  }
}

const live = new Set<Service>();
// A failed or interrupted test may never reach its afterEach, so the worker cleans up as it goes.
process.once("exit", () => live.forEach((s) => s.destroy()));
for (const signal of ["SIGTERM", "SIGHUP"] as const) {
  process.once(signal, () => process.exit(128 + (signal === "SIGTERM" ? 15 : 1)));
}

/** A real service with its own state and its own private tmux server. */
export class Service {
  readonly root = makeRoot();
  readonly socket = basename(this.root);
  process: ChildProcess | null = null;
  private readonly children: ChildProcess[] = [];

  port: number;
  private readonly portGiven: boolean;

  constructor(readonly name: string, port?: number) {
    this.portGiven = port !== undefined;
    this.port = port ?? freePort();
    live.add(this);
    const bin = join(this.root, "bin");
    mkdirSync(bin);
    mkdirSync(join(this.root, "project"));
    for (const [file, body] of [["claude", AGENT], ["codex", AGENT], ["agy", BROKEN], ["update.sh", "exit 0\n"]]) {
      writeFileSync(join(bin, file), body);
      chmodSync(join(bin, file), 0o755);
    }
    mkdirSync(join(this.root, "state"));
    this.tmux("-f", "/dev/null", "new-session", "-d", "-s", "keeper");
    this.tmux("set-option", "-g", "default-shell", "/bin/sh");
  }

  get url() {
    return `http://127.0.0.1:${this.port}`;
  }

  private env() {
    const bin = join(this.root, "bin");
    return {
      ...process.env,
      PATH: `${bin}:/usr/local/bin:/usr/bin:/bin`,
      HOME: this.root,
      SHELL: "/bin/sh",
      // The sessions' shells save no history as the server goes down.
      HISTFILE: "/dev/null",
      AGENTOP_HOME: join(this.root, "state"),
      AGENTOP_TMUX_SOCKET: this.socket,
      // Never the real updater, which would act on this checkout.
      AGENTOP_UPDATE_SCRIPT: join(bin, "update.sh"),
      // No asking the checkout's remote what's newer: it takes seconds, and a newer commit adds a button to the header.
      GIT_ALLOW_PROTOCOL: "none",
      PYTHONPATH: resolve("../src"),
    };
  }

  /** Make the next start look like it runs under systemd. */
  managed() {
    for (const [file, body] of [["systemctl", SYSTEMCTL(this.root)], ["systemd-run", SYSTEMD_RUN(this.root)]]) {
      writeFileSync(join(this.root, "bin", file), body);
      chmodSync(join(this.root, "bin", file), 0o755);
    }
    return this;
  }

  requested(action: "restart" | "stop") {
    return existsSync(join(this.root, action));
  }

  /** What scripts/self-update.sh would write. Passing nothing means the update has ended. */
  reportUpdate(state: string, fields: Record<string, string | null> = {}) {
    writeFileSync(join(this.root, "state/state/update-status.json"), JSON.stringify({ state, ...fields }));
    if (state !== "running") rmSync(join(this.root, "updating"), { force: true });
  }

  tmux(...args: string[]): string {
    // This starts the private server, and its sessions take its environment:
    // the test's own home, never the real one.
    return execFileSync("tmux", ["-L", this.socket, ...args], { encoding: "utf8", env: { ...this.env(), TMUX: "" } });
  }

  async start(webDir = process.env.AGENTOP_E2E_WEB_DIR) {
    // Another worker can take a port between its probe and this service's bind.
    for (let tries = 1; !(await this.launch(webDir)); tries++) {
      await this.stop();
      if (this.portGiven || tries === 3) throw new Error("service did not start");
      this.port = freePort();
    }
    return this;
  }

  /** Whether what answers on the port is this service: health doesn't say who, and only this one takes its token. */
  private async answers() {
    if (!(await fetch(`${this.url}/api/v3/conn/health`)).ok) return false;
    const made = await fetch(`${this.url}/api/v3/auth`, {
      method: "POST",
      headers: { Authorization: `Bearer ${this.token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ name: "harness" }),
    });
    if (made.status !== 201) return false;
    const { token } = await made.json();
    await fetch(`${this.url}/api/v3/ops/signout`, { method: "POST", headers: { Authorization: `Bearer ${token}` } });
    return true;
  }

  private async launch(webDir: string | undefined) {
    const command = webDir
      ? ["-c", "import os; from pathlib import Path; import agentop.api as api; api.WEB_DIR = Path(os.environ['AGENTOP_E2E_WEB_DIR']); from agentop.service.v3.common import instance; instance.WEB_INDEX = api.WEB_DIR / 'index.html'; from agentop.cli import main; main()"]
      : ["-m", "agentop.cli"];
    this.process = spawn(PYTHON, [...command, "serve", "--port", String(this.port), "--name", this.name], {
      env: { ...this.env(), AGENTOP_E2E_WEB_DIR: webDir },
      stdio: "ignore",
    });
    for (let i = 0; i < 100; i++) {
      try {
        if (await this.answers()) return true;
      } catch {
        // Not up yet.
      }
      if (this.process.exitCode !== null) return false;
      await new Promise((r) => setTimeout(r, 100));
    }
    return false;
  }

  cli(args: string[], session?: string): string {
    const pane = session ? this.tmux("display-message", "-p", "-t", `=${session}:`, "#{pane_id}").trim() : "";
    return execFileSync(PYTHON, ["-m", "agentop.cli", ...args], {
      encoding: "utf8", env: { ...this.env(), TMUX: "", TMUX_PANE: pane },
    });
  }

  /** Change a session's registry record, as a plugin does: the service lists it at its next tick. */
  upsertRecord(session: string, fields: Record<string, unknown>) {
    execFileSync(PYTHON, ["-c", "import json, sys; from agentop.core import records; records.upsert_session(sys.argv[1], json.loads(sys.argv[2]))",
      session, JSON.stringify(fields)], { env: { ...this.env(), TMUX: "" } });
  }

  recordingAgents() {
    for (const tool of ["claude", "codex"]) {
      writeFileSync(join(this.root, "bin", tool), RECORDING_AGENT);
    }
    return this;
  }

  runFromPane(session: string, args: string[], stdin: Buffer = Buffer.alloc(0)) {
    const directory = mkdtempSync(join(this.root, "cli-"));
    const quote = (value: string) => "'" + value.replaceAll("'", "'\\''") + "'";
    const input = join(directory, "in");
    const output = join(directory, "out");
    const error = join(directory, "err");
    const done = join(directory, "exit");
    writeFileSync(input, stdin);
    const command = [PYTHON, "-m", "agentop.cli", ...args].map(quote).join(" ");
    this.tmux("new-window", "-d", "-t", `=${session}:`,
      `${command} <${quote(input)} >${quote(output)} 2>${quote(error)}; echo $? >${quote(done)}`);
    return () => {
      if (!existsSync(done) || !readFileSync(done, "utf8").trim()) return undefined;
      return { code: Number(readFileSync(done, "utf8")), stdout: readFileSync(output, "utf8"), stderr: readFileSync(error, "utf8") };
    };
  }

  async stop() {
    const process = this.process;
    this.process = null;
    if (!process || process.exitCode !== null || process.signalCode !== null) return;
    const exited = new Promise((r) => process.once("exit", r));
    process.kill();
    await exited;
  }

  get token(): string {
    return JSON.parse(readFileSync(join(this.root, "state/service.json"), "utf8")).token;
  }

  get connectInfo() {
    return `${this.url}#token=${this.token}`;
  }

  get signedInUrl() {
    return `${this.url}/#token=${this.token}`;
  }

  /** Another process of this test's, ended with it. */
  track(child: ChildProcess) {
    this.children.push(child);
    return child;
  }

  async dispose() {
    await this.stop();
    this.destroy();
  }

  destroy() {
    live.delete(this);
    for (const child of this.children.splice(0)) child.kill("SIGKILL");
    wipe(this.root, this.socket, this.process?.pid);
    this.process = null;
  }
}
