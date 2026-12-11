import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { existsSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { makeRoot, PREFIX, sweep, wipe } from "./leftovers";

// A sweep from another run must never remove a root that is being made: the race behind "ENOENT state/service.json".
test("a concurrent sweep leaves roots that are being made, each with its owner", async () => {
  const roots: string[] = [];
  let making = true;
  const sweeping = (async () => {
    while (making) {
      sweep();
      await new Promise((r) => setImmediate(r));
    }
  })();
  for (let i = 0; i < 60; i++) {
    const root = makeRoot();
    roots.push(root);
    // The root's tmux server, as a Service makes it: its socket must survive a sweep that scanned before the root existed.
    execFileSync("tmux", ["-L", root.split("/").pop()!, "-f", "/dev/null", "new-session", "-d", "-s", "keeper"], { env: { ...process.env, TMUX: "" } });
    await new Promise((r) => setImmediate(r));
  }
  making = false;
  await sweeping;
  try {
    for (const root of roots) {
      expect(root.startsWith(join(tmpdir(), PREFIX))).toBe(true);
      expect(existsSync(join(root, "owner")), root).toBe(true);
      expect(() => execFileSync("tmux", ["-L", root.split("/").pop()!, "has-session", "-t", "keeper"], { env: { ...process.env, TMUX: "" }, stdio: "ignore" }), `tmux of ${root}`).not.toThrow();
    }
    expect(readdirSync(tmpdir()).filter((name) => name.startsWith("agentop-building-"))).toEqual([]);
  } finally {
    roots.forEach((root) => wipe(root, root.split("/").pop()!));
  }
});
