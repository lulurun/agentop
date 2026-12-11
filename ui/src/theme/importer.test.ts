import { describe, expect, it, vi } from "vitest";
import { describeError, inspectFile, storageProblem } from "./importer";
import { maxPackageBytes } from "./package";

const header = { format: "agentop-theme", schema: 1, id: "unit", name: "Unit" };
const file = (content: unknown) => new File([typeof content === "string" ? content : JSON.stringify(content)], "t.json");

describe("theme import inspection", () => {
  it("refuses an oversized file from its size without reading it", async () => {
    const arrayBuffer = vi.fn();
    const result = await inspectFile({ size: maxPackageBytes + 1, arrayBuffer } as unknown as File);
    expect(result).toMatchObject({ ok: false, message: expect.stringContaining("6 MiB") });
    expect(arrayBuffer).not.toHaveBeenCalled();
  });

  it("names the reason for malformed, future and duplicate input", async () => {
    expect(await inspectFile(file("{ nope"))).toMatchObject({ ok: false, message: expect.stringContaining("not valid JSON") });
    expect(await inspectFile(file({ ...header, schema: 2 }))).toMatchObject({ ok: false, message: expect.stringContaining("newer agentop") });
    expect(await inspectFile(file('{"format":"agentop-theme","schema":1,"id":"a","name":"A","name":"B"}'))).toMatchObject({
      ok: false, message: 'Duplicate JSON key: "name".',
    });
  });

  it("reports every failing pair with its ratio and floor, and passes a partial theme that keeps legacy ratios", async () => {
    const failing = await inspectFile(file({ ...header, dark: { text: "#6a7280", focus: "#1c222b" } }));
    if (failing.ok) throw new Error("expected a failure");
    expect(failing.details.length).toBeGreaterThan(10);
    expect(failing.details.every((line) => /^(dark|light) .+ \/ .+: \d+\.\d\d < \d+\.\d\d$/.test(line))).toBe(true);
    expect(failing.details.some((line) => /< 4\.50$/.test(line))).toBe(true);
    expect(failing.details.some((line) => /dark focus \/ .+ < 3\.00$/.test(line))).toBe(true);
    const passing = await inspectFile(file({ ...header, dark: { action: "#9db2ff" } }));
    expect(passing).toMatchObject({ ok: true });
    if (passing.ok) expect(passing.inherited.length).toBeGreaterThan(0);
  });

  it("explains storage that is missing or full", () => {
    expect(describeError(new DOMException("full", "QuotaExceededError"))).toContain("no room");
    vi.stubGlobal("indexedDB", undefined);
    expect(storageProblem()).toContain("IndexedDB");
    vi.unstubAllGlobals();
  });
});
