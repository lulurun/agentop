import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "../../api/client";
import type { PluginContext } from "../types";
import { plugin as inputPlugin } from "./index";
import { modeStore, type ContextUsage } from "./state";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const usageOf = (tokens: number | null, window = 200_000): ContextUsage => ({
  tokens,
  window: tokens === null ? null : window,
  percent: tokens === null ? null : (100 * tokens) / window,
  warn_above: 60,
  warn: tokens !== null && tokens * 5 > window * 3,
});

const session = (id: string) => ({ id, display_name: id, managed: true, readonly: false, status: "running" }) as unknown as Session;

describe("Input bar context warning", () => {
  let root: Root;
  let host: HTMLDivElement;
  let usage: Record<string, ContextUsage | Promise<ContextUsage>>;
  const get = vi.fn((path: string) => {
    const id = decodeURIComponent(path.split("/")[2]);
    if (path.endsWith("/reception")) return Promise.resolve({ enabled: false });
    const found = usage[id];
    return found instanceof Promise ? found : found ? Promise.resolve(found) : Promise.reject(new Error("no route"));
  });
  const context = { id: "input", info: {}, client: { get, post: vi.fn(), patch: vi.fn() }, onEvent: () => () => {} } as unknown as PluginContext;
  const terminal = { takeInput: () => {}, type: () => true };
  const Bar = inputPlugin.terminalInput!;
  const show = async (id: string) => {
    await act(async () => root.render(createElement(Bar, { session: session(id), plugin: context, terminal })));
  };
  const warning = () => host.querySelector(".context-warning");
  const box = () => host.querySelector("textarea")!;
  const poll = async () => {
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
  };

  beforeEach(() => {
    localStorage.clear();
    modeStore.set("bar");
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
    usage = {};
    get.mockClear();
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  it("shows nothing at exactly 60% and the actual share just over it", async () => {
    usage.one = usageOf(120_000);
    await show("one");
    expect(warning()).toBeNull();
    usage.one = usageOf(120_001);
    await poll();
    expect(warning()?.textContent).toBe("Context >60%");
    expect(warning()?.getAttribute("role")).toBe("status");
    expect(warning()?.getAttribute("aria-label")).toMatch(/^Context >60% full\. .*120,001 of 200,000 tokens/);
    usage.one = usageOf(145_000);
    await poll();
    expect(warning()?.textContent).toBe("Context 72%");
  });

  it("goes when usage turns unknown or cleared, and when the request fails", async () => {
    usage.one = usageOf(150_000);
    await show("one");
    expect(warning()?.textContent).toBe("Context 75%");
    usage.one = usageOf(null);
    await poll();
    expect(warning()).toBeNull();
    usage.one = usageOf(150_000);
    await poll();
    expect(warning()).not.toBeNull();
    delete usage.one;
    await poll();
    expect(warning()).toBeNull();
  });

  it("follows the session shown, never showing the last one's usage, and keeps each draft", async () => {
    usage.one = usageOf(190_000);
    let resolveTwo: (value: ContextUsage) => void = () => {};
    usage.two = new Promise((resolve) => (resolveTwo = resolve));
    await show("one");
    expect(warning()?.textContent).toBe("Context 95%");
    await act(async () => {
      box().focus();
    });
    await show("two");
    // Two's answer hasn't come: one's warning must not stand in for it.
    expect(warning()).toBeNull();
    await act(async () => resolveTwo(usageOf(130_000)));
    expect(warning()?.textContent).toBe("Context 65%");
    usage.two = usageOf(1_000);
    await poll();
    expect(warning()).toBeNull();
    await show("one");
    expect(warning()?.textContent).toBe("Context 95%");
  });

  it("never touches the draft, its focus or its caret", async () => {
    usage.one = usageOf(1_000);
    await show("one");
    const text = box();
    await act(async () => {
      text.focus();
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      setter.call(text, "half written");
      text.dispatchEvent(new Event("input", { bubbles: true }));
      text.setSelectionRange(4, 4);
    });
    usage.one = usageOf(170_000);
    await poll();
    expect(warning()?.textContent).toBe("Context 85%");
    expect(box()).toBe(text);
    expect(text.value).toBe("half written");
    expect(document.activeElement).toBe(text);
    expect(text.selectionStart).toBe(4);
    expect(text.readOnly).toBe(false);
    expect(localStorage.getItem("agentop.input.draft.one")).toBe("half written");
  });

  it("shows beside the toggle while the terminal takes the typing", async () => {
    usage.one = usageOf(130_000);
    modeStore.set("terminal");
    await show("one");
    expect(host.querySelector('.input-bar[data-mode="terminal"] .context-warning')?.textContent).toBe("Context 65%");
  });
});
