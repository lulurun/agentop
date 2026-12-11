import { expect, test } from "@playwright/test";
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
  for (let i = 0; i < 150; i++) {
    roots.push(makeRoot());
    await new Promise((r) => setImmediate(r));
  }
  making = false;
  await sweeping;
  try {
    for (const root of roots) {
      expect(root.startsWith(join(tmpdir(), PREFIX))).toBe(true);
      expect(existsSync(join(root, "owner")), root).toBe(true);
    }
    expect(readdirSync(tmpdir()).filter((name) => name.startsWith("agentop-building-"))).toEqual([]);
  } finally {
    roots.forEach((root) => wipe(root, root.split("/").pop()!));
  }
});
