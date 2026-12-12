// @vitest-environment node
import { describe, expect, it, vi } from "vitest";
import { contractVersion, readCache, themeCacheBase } from "./grammar";

const { readFileSync } = await vi.importActual<{ readFileSync(path: URL, encoding: "utf8"): string }>("node:fs");
const { runInNewContext } = await vi.importActual<{ runInNewContext(code: string, context: object): unknown }>("node:vm");
const script = readFileSync(new URL("../../public/theme-boot.js", import.meta.url), "utf8");
const base = themeCacheBase();
const key = "boot-fixture@abcdef0123456789.4";
const cache = {
  v: 1, id: "boot-fixture", rev: "abcdef0123456789", inst: 4, base, contract: contractVersion,
  shared: { "radius-sm": "0px" }, dark: {}, light: {}, hooks: {}, fonts: [],
};

function boot(raw: string) {
  const nodes = new Map<string, { id: string; textContent: string }>();
  const values = new Map([["agentop.themeCache", raw], ["agentop.themeId", key]]);
  runInNewContext(script, {
    window: { addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) },
    document: {
      documentElement: { dataset: {}, setAttribute() {}, removeAttribute() {}, toggleAttribute() {} },
      querySelector: () => ({ content: base, dataset: {} }),
      getElementById: (id: string) => nodes.get(id),
      createElement: () => ({
        id: "", textContent: "",
        remove() { nodes.delete(this.id); },
      }),
      head: { append: (node: { id: string; textContent: string }) => nodes.set(node.id, node) },
    },
    localStorage: { getItem: (name: string) => values.get(name) ?? null },
    location: { search: "" },
    getComputedStyle: () => ({ getPropertyValue: () => "" }),
    URLSearchParams, TextEncoder,
  });
  return nodes.get("agentop-theme")?.textContent;
}

describe("E10 classic boot and runtime cache parity", () => {
  it.each([
    ["one-token", JSON.stringify(cache), true],
    ["canonical colors", JSON.stringify({ ...cache, dark: { "term-selection": "#AABBCCDD" } }), true],
    ["valid shadow and shape bounds", JSON.stringify({ ...cache, light: { "shadow-menu": "-24px 24px 48px #12345678", "radius-pill": "999px" } }), true],
    ["hooks and font roles", JSON.stringify({ ...cache, hooks: { "tab-style": "underline" }, fonts: ["ui", "code"] }), true],
    ["escaped duplicate key", JSON.stringify(cache).replace('"radius-sm":"0px"', '"radius-sm":"0px","radius-\\u0073m":"4px"'), false],
    ["unknown token", JSON.stringify({ ...cache, light: { mystery: "#123456" } }), false],
    ["unknown hook", JSON.stringify({ ...cache, hooks: { mystery: "edge" } }), false],
    ["unknown field", JSON.stringify({ ...cache, css: ":root {}" }), false],
    ["injected declaration", JSON.stringify({ ...cache, shared: { text: "#ffffff;}body{display:none" } }), false],
    ["color newline", JSON.stringify({ ...cache, shared: { text: "#ffffff\n" } }), false],
    ["font-family injection", JSON.stringify({ ...cache, fonts: ["url(evil)"] }), false],
    ["repeated roles", JSON.stringify({ ...cache, fonts: ["ui", "ui"] }), false],
    ["out-of-bounds radius", JSON.stringify({ ...cache, shared: { "radius-sm": "16.01px" } }), false],
    ["fingerprint mismatch", JSON.stringify({ ...cache, base: "aaaaaaaaaaaaaaaa" }), false],
    ["identity mismatch", JSON.stringify({ ...cache, inst: 5 }), false],
    ["stale renderer contract", JSON.stringify({ ...cache, contract: 1 }), false],
    ["future renderer contract", JSON.stringify({ ...cache, contract: 3 }), false],
    ["effects are never allowed in the cache", JSON.stringify({ ...cache, effects: { pulse: "gentle" } }), false],
    ["effect CSS variables are not cache tokens", JSON.stringify({ ...cache, dark: { "theme-select-glow": "none" } }), false],
    ["oversize", JSON.stringify(cache) + " ".repeat(16384), false],
    ["corrupted", "{", false],
  ] as const)("%s", (_label, raw, accepted) => {
    if (accepted) expect(() => readCache(raw, base, key)).not.toThrow();
    else expect(() => readCache(raw, base, key)).toThrow();
    const css = boot(raw);
    expect(css !== undefined).toBe(accepted);
    if (raw === JSON.stringify(cache)) expect(css).toBe(":root:root:root{--radius-sm:0px;}");
  });
});
