import { describe, expect, it } from "vitest";
import { contrastReport } from "./contrast";
import { inspectFile } from "./importer";
import { parseTheme } from "./package";

const header = {
  format: "agentop-theme", schema: 2, id: "tested-effects", name: "Tested effects",
  shared: { hooks: { "tab-style": "underline" } },
};
const encode = (json: string) => new TextEncoder().encode(json);
const parse = (patch: object) => parseTheme(encode(JSON.stringify({ ...header, ...patch })));
const inspect = (patch: object) => inspectFile(new File([JSON.stringify({ ...header, ...patch })], "theme.json"));

describe("declarative effect packages", () => {
  it("normalizes an equal-stop accent, keeps effect scopes independent, and retains unrelated warnings", () => {
    const theme = parse({
      effects: { light: { tabAccent: ["#AABBCC", "#aabbcc"], glow: "soft" }, pulse: "gentle", dark: {} },
      someday: 1, dark: { extraToken: "glow" },
    });
    expect(theme.effects).toEqual({ light: { tabAccent: ["#aabbcc", "#aabbcc"], glow: "soft" }, pulse: "gentle" });
    expect(theme.warnings).toEqual(["Unknown theme field: someday", "Unknown theme value: dark.extraToken"]);
  });

  it("preserves the schema-1 discard and warning", () => {
    const theme = parse({ schema: 1, effects: { pulse: "gentle", dark: { notValidInSchema2: "on" } } });
    expect(theme.effects).toBeUndefined();
    expect(theme.warnings).toEqual(["Unknown theme field: effects"]);
  });

  it.each([
    ["absent effects", {}, /requires an effects object/],
    ["null", { effects: null }, /Expected an object/],
    ["empty scopes", { effects: { dark: {}, light: {} } }, /at least one effect/],
    ["array scope", { effects: { dark: [] } }, /Expected an object/],
    ["unknown key", { effects: { shared: { glow: "soft" } } }, /Unknown theme effect: shared/],
    ["unknown scheme key", { effects: { dark: { "body > main": "soft" } } }, /Unknown theme effect: dark/],
    ["unbounded pulse", { effects: { pulse: { duration: 100 } } }, /Invalid theme effect: pulse/],
    ["injected glow", { effects: { dark: { glow: "soft;display:none" } } }, /Invalid theme effect: dark.glow/],
    ["third stop", { effects: { dark: { tabAccent: ["#112233", "#445566", "#778899"] } } }, /two opaque hex/],
    ["alpha stop", { effects: { dark: { tabAccent: ["#11223380", "#445566"] } } }, /two opaque hex/],
    ["CSS stop", { effects: { dark: { tabAccent: ["#112233", "var(--text)"] } } }, /two opaque hex/],
    ["newline after a stop", { effects: { dark: { tabAccent: ["#112233\n", "#445566"] } } }, /two opaque hex/],
    ["URL stop", { effects: { dark: { tabAccent: ["#112233", "url(https://example.org)"] } } }, /two opaque hex/],
    ["nested effects", { effects: { pulse: "gentle" }, dark: { effects: {} } }, /top-level effects object/],
    ["accent without underline", { shared: {}, effects: { dark: { tabAccent: ["#112233", "#445566"] } } }, /requires shared tab-style/],
    ["accent with pill", { shared: { hooks: { "tab-style": "pill" } }, effects: { light: { tabAccent: ["#112233", "#445566"] } } }, /requires shared tab-style/],
  ] as const)("refuses %s through file inspection", async (_label, patch, message) => {
    expect(await inspect(patch)).toMatchObject({ ok: false, message: expect.stringMatching(message) });
  });

  it("rejects an escaped duplicate effect key", () => {
    const raw = JSON.stringify({ ...header, effects: { dark: { glow: "soft" } } })
      .replace('"glow":"soft"', '"glow":"soft","\\u0067low":"bright"');
    expect(() => parseTheme(encode(raw))).toThrow('Duplicate JSON key: "glow"');
  });

  it("checks the full glow range against the open and hovered trigger surface and checks only the chosen scheme", async () => {
    const safe = await inspect({ effects: { dark: { glow: "soft" } } });
    expect(safe.ok).toBe(true);
    const bright = await inspect({ effects: { dark: { glow: "bright" } } });
    expect(bright).toMatchObject({
      ok: false,
      details: expect.arrayContaining([expect.stringMatching(/^dark quiet \/ line with bright focus glow: .* < 3\.00$/)]),
    });
    expect(await inspect({ dark: { quiet: "#a7b4c2" }, effects: { dark: { glow: "bright" } } })).toMatchObject({ ok: true });
  });

  it("checks the static busy dot and does not treat decorative tab stops as backgrounds for ink", () => {
    const onlyAccent = parse({ effects: { dark: { tabAccent: ["#ff0000", "#009900"] } } });
    expect(contrastReport(onlyAccent)).toEqual(contrastReport(parse({ schema: 1 })));
    const pulse = parse({ effects: { pulse: "gentle" }, dark: { action: "#12161c" } });
    expect(contrastReport(pulse).failures).toContain("dark busy dot / term-bg: 1.00 < 3.00");
  });
});
