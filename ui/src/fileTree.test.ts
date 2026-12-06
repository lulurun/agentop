import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { FilesSection } from "./components/FilesSection";
import { folderKey, MAX_OPEN_FOLDERS, useFileTree } from "./fileTree";
import { useApp } from "./store";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const original = useApp.getState();
let host: HTMLDivElement;
let root: ReturnType<typeof createRoot>;
let reads: { path: string; resolve(listing: unknown): void }[];

const listing = (root: string, names: string[]) => ({
  root, truncated: false, entries: names.map((name) => ({ name, path: name, is_dir: true })),
});
const shown = () => [...host.querySelectorAll<HTMLButtonElement>("button.file-row")].map((b) => b.lastElementChild?.textContent);
const settle = (index: number, value: unknown) => act(async () => { reads[index].resolve(value); await Promise.resolve(); });

beforeEach(() => {
  reads = [];
  vi.stubGlobal("fetch", (url: string) => {
    if (String(url).includes("source=memory")) return Promise.resolve(new Response(JSON.stringify(listing("/m", [])), { status: 200 }));
    return new Promise((resolve) => reads.push({ path: String(url), resolve: (value) => resolve(new Response(JSON.stringify(value), { status: 200 })) }));
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  act(() => useApp.setState({ activeId: "host-a" }));
  act(() => useFileTree.setState({ open: new Set() }));
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  act(() => useApp.setState(original));
  vi.unstubAllGlobals();
});

it("never shows one connection's listing for another, and drops late answers", async () => {
  act(() => root.render(createElement(FilesSection, { sessionId: "one", tool: null })));
  await settle(0, listing("/a", ["from-a"]));
  expect(shown()).toEqual(["from-a"]);
  act(() => host.querySelector<HTMLButtonElement>("button.file-row")!.click());
  expect(useFileTree.getState().open.has(folderKey("host-a", "one", "workdir", "/a", "from-a"))).toBe(true);
  await settle(1, listing("/a", []));

  // Same session id on another connection: nothing from host-a stays clickable while host-b's read (2) is pending.
  act(() => useApp.setState({ activeId: "host-b" }));
  expect(reads).toHaveLength(3);
  expect(shown()).toEqual([]);
  await settle(2, listing("/b", ["from-b"]));
  expect(shown()).toEqual(["from-b"]);
  expect(host.querySelector("button.file-row")!.getAttribute("aria-expanded")).toBe("false");

  // Back to host-a (read 3), then to host-b (read 4) and back before either answers.
  act(() => useApp.setState({ activeId: "host-a" }));
  expect(shown()).toEqual([]);
  act(() => useApp.setState({ activeId: "host-b" }));
  expect(shown()).toEqual(["from-b"]);
  act(() => useApp.setState({ activeId: "host-a" }));
  await settle(4, listing("/b", ["late-b"]));
  expect(shown()).toEqual([]);
  await settle(5, listing("/a", ["from-a"]));
  expect(shown()).toEqual(["from-a"]);
  expect(host.querySelector("button.file-row")!.getAttribute("aria-expanded")).toBe("true");
  await settle(3, listing("/a", ["stale-a"]));
  expect(shown()).toEqual(["from-a"]);
});

it("keeps expansion across a reload of the same folder", async () => {
  act(() => root.render(createElement(FilesSection, { sessionId: "one", tool: null })));
  await settle(0, listing("/a", ["kept"]));
  act(() => host.querySelector<HTMLButtonElement>('button[aria-label="Reload files"]')!.click());
  // The old listing of the same folder stays while it is read again.
  expect(shown()).toEqual(["kept"]);
});

it("bounds the open folders it keeps, dropping the least recently toggled", () => {
  const toggle = useFileTree.getState().toggle;
  const keys = Array.from({ length: MAX_OPEN_FOLDERS + 5 }, (_, i) => folderKey("c", "s", "workdir", "/r", `d${i}`));
  act(() => keys.forEach(toggle));
  const open = useFileTree.getState().open;
  expect(open.size).toBe(MAX_OPEN_FOLDERS);
  expect(open.has(keys[0])).toBe(false);
  expect(open.has(keys.at(-1)!)).toBe(true);
  expect(JSON.parse(localStorage.getItem("agentop.open-folders")!)).toHaveLength(MAX_OPEN_FOLDERS);
});
