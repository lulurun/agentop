import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "../../api/client";
import type { PluginContext } from "../types";
import { plugin as inputPlugin } from "./index";
import { modeStore } from "./state";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const session = { id: "one", display_name: "one", managed: true, readonly: false, status: "running" } as unknown as Session;
const verdict = { id: "c1", verdict: "clear", reason: "New work.", by: "test" };

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((a, b) => { resolve = a; reject = b; });
  return { promise, resolve, reject };
}

describe("Input bar composer", () => {
  let root: Root;
  let host: HTMLDivElement;
  let reception: boolean;
  let coarse: boolean;
  let posts: [string, unknown][];
  let reply: (path: string) => Promise<unknown>;
  const type = vi.fn((_: string) => true);
  const context = {
    id: "input",
    info: {},
    onEvent: () => () => {},
    client: {
      get: vi.fn((path: string) => (path.endsWith("/reception") ? Promise.resolve({ enabled: reception }) : Promise.reject(new Error("no route")))),
      post: vi.fn((path: string, body: unknown) => {
        posts.push([path.split("/").pop()!, body]);
        return reply(path);
      }),
      patch: vi.fn(),
    },
  } as unknown as PluginContext;

  const box = () => host.querySelector("textarea")!;
  const composer = () => host.querySelector<HTMLElement>(".composer")!;
  const sendButton = () => host.querySelector<HTMLButtonElement>(".input-send")!;
  const button = (name: string) => [...host.querySelectorAll("button")].find((b) => b.getAttribute("aria-label") === name || b.textContent === name)!;
  const click = (name: string) => act(async () => button(name).click());
  const show = () => act(async () => root.render(createElement(inputPlugin.terminalInput!, { session, plugin: context, terminal: { takeInput: () => {}, type } })));
  const fill = (value: string) =>
    act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(box(), value);
      box().dispatchEvent(new Event("input", { bubbles: true }));
    });
  /** Whether the composer took the key; otherwise the browser would type it. */
  const key = async (init: KeyboardEventInit & { keyCode?: number }, target: Element = box()) => {
    const event = new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init });
    if (init.keyCode) Object.defineProperty(event, "keyCode", { value: init.keyCode });
    await act(async () => void target.dispatchEvent(event));
    return event.defaultPrevented;
  };

  beforeEach(() => {
    localStorage.clear();
    modeStore.set("bar");
    reception = false;
    coarse = false;
    posts = [];
    reply = () => Promise.resolve({});
    type.mockReset().mockReturnValue(true);
    vi.stubGlobal("matchMedia", (query: string) => ({ matches: query === "(pointer: coarse)" && coarse }));
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.unstubAllGlobals();
  });

  it("is a form of class composer inside the bar, with no Stop, abort or attachment control", async () => {
    reception = true;
    await show();
    expect(host.querySelector('.input-bar[data-mode="bar"] > form.composer')).toBe(composer());
    expect(host.querySelector(".input-bar")!.getAttribute("data-locked")).toBeNull();
    expect([...host.querySelectorAll("button, input, [role=button]")].map((el) => el.getAttribute("aria-label"))).toEqual([
      "tmux prefix, Control B", "Escape", "Up arrow", "Down arrow", "Enter", "Tab", "Shift Tab", "1", "2", "3",
      "Reception", "Type in the terminal", "Press Enter",
    ]);
  });

  it.each([
    ["Enter", {}, true],
    ["Ctrl+Enter", { ctrlKey: true }, true],
    ["Cmd+Enter", { metaKey: true }, true],
    ["Shift+Enter", { shiftKey: true }, false],
    ["Alt+Enter", { altKey: true }, false],
  ])("with a keyboard, %s", async (_, modifiers, sends) => {
    await show();
    await fill("hello");
    expect(await key({ key: "Enter", ...modifiers })).toBe(sends);
    expect(posts).toEqual(sends ? [["prompt", { text: "hello", clear: false, check: null }]] : []);
  });

  it("on a touch screen, Enter is a new line and Ctrl+Enter sends", async () => {
    coarse = true;
    await show();
    await fill("hello");
    expect(box().getAttribute("enterkeyhint")).toBe("enter");
    expect(await key({ key: "Enter" })).toBe(false);
    expect(posts).toEqual([]);
    expect(await key({ key: "Enter", ctrlKey: true })).toBe(true);
    expect(posts).toHaveLength(1);
  });

  it("leaves an IME's Enter to the composition", async () => {
    await show();
    await fill("nihon");
    expect(await key({ key: "Enter", isComposing: true })).toBe(false);
    expect(await key({ key: "Enter", keyCode: 229 })).toBe(false);
    expect(await key({ key: "Enter", ctrlKey: true, isComposing: true })).toBe(false);
    expect(posts).toEqual([]);
  });

  it("sends an empty prompt as Enter, without asking reception", async () => {
    reception = true;
    await show();
    expect(sendButton().getAttribute("aria-label")).toBe("Press Enter");
    await act(async () => sendButton().click());
    expect(posts).toEqual([["prompt", { text: "", clear: false, check: null }]]);
  });

  it("types what follows ^B into the terminal, text or key, and cancels on an empty send", async () => {
    await show();
    await click("tmux prefix, Control B");
    expect(composer().hasAttribute("data-prefix")).toBe(true);
    expect(sendButton().getAttribute("aria-label")).toBe("Send to tmux");
    await fill("c");
    await key({ key: "Enter" });
    expect(type).toHaveBeenLastCalledWith("\x02c");
    expect(box().value).toBe("");
    expect(composer().hasAttribute("data-prefix")).toBe(false);

    await click("tmux prefix, Control B");
    await click("Up arrow");
    expect(type).toHaveBeenLastCalledWith("\x02\x1b[A");

    await click("tmux prefix, Control B");
    await key({ key: "Enter" });
    expect(composer().hasAttribute("data-prefix")).toBe(false);
    expect(type).toHaveBeenCalledTimes(2);
    expect(posts).toEqual([]);

    type.mockReturnValue(false);
    await click("tmux prefix, Control B");
    await fill("d");
    await key({ key: "Enter" });
    expect(box().value).toBe("d");
    expect(host.querySelector(".input-error")!.textContent).toBe("The terminal isn't connected");
  });

  it("holds the prompt while checking; Send now sends it and ignores the late verdict", async () => {
    reception = true;
    const check = deferred<typeof verdict>();
    reply = (path) => (path.endsWith("/check") ? check.promise : Promise.resolve({}));
    await show();
    await fill("write the guide");
    await key({ key: "Enter" });
    expect(composer().getAttribute("data-reception")).toBe("checking");
    expect(box().readOnly).toBe(true);
    expect(sendButton().disabled).toBe(true);
    expect(await key({ key: "Enter" })).toBe(true);
    await click("Send now");
    expect(posts).toEqual([["check", { text: "write the guide" }], ["prompt", { text: "write the guide", clear: false, check: null }]]);
    await act(async () => check.resolve(verdict));
    expect(composer().getAttribute("data-reception")).toBeNull();
    expect(posts).toHaveLength(2);
  });

  it.each([
    ["Clear context & send", true],
    ["Send as is", false],
  ])("asks about new work; %s", async (name, clear) => {
    reception = true;
    const prompt = deferred<unknown>();
    reply = (path) => (path.endsWith("/check") ? Promise.resolve(verdict) : prompt.promise);
    await show();
    await fill("write the guide");
    await key({ key: "Enter" });
    expect(composer().getAttribute("data-reception")).toBe("ask");
    expect(document.activeElement).toBe(host.querySelector(".reception-primary"));
    await click(name);
    expect(posts[1]).toEqual(["prompt", { text: "write the guide", clear, check: "c1" }]);
    expect(composer().getAttribute("data-reception")).toBe(clear ? "clearing" : "ask");
    if (clear) expect(box().readOnly).toBe(true);
    await act(async () => prompt.resolve({}));
    expect(composer().getAttribute("data-reception")).toBeNull();
    expect(box().value).toBe("");
    expect(host.querySelector(".input-note")?.textContent).toBe(clear ? "Context cleared, then sent" : undefined);
  });

  it.each(["Keep editing", "Escape while asking", "Escape while checking", "typing"])("goes back to editing on %s", async (way) => {
    reception = true;
    const check = deferred<typeof verdict>();
    reply = () => check.promise;
    await show();
    await fill("write the guide");
    await key({ key: "Enter" });
    if (way !== "Escape while checking") await act(async () => check.resolve(verdict));
    if (way === "Keep editing") await click("Keep editing");
    else if (way === "typing") await fill("write the guide!");
    else expect(await key({ key: "Escape" })).toBe(true);
    await act(async () => check.resolve(verdict));
    expect(composer().getAttribute("data-reception")).toBeNull();
    expect(box().value).toBe(way === "typing" ? "write the guide!" : "write the guide");
    expect(posts.map(([what]) => what)).toEqual(["check"]);
  });

  it("sends anyway when the check fails", async () => {
    reception = true;
    reply = (path) => (path.endsWith("/check") ? Promise.reject(new Error("down")) : Promise.resolve({}));
    await show();
    await fill("hello");
    await key({ key: "Enter" });
    expect(posts.map(([what]) => what)).toEqual(["check", "prompt"]);
  });

  it("while a request is out, disables the keys and the send, and sends nothing twice", async () => {
    const prompt = deferred<unknown>();
    reply = () => prompt.promise;
    await show();
    await fill("hello");
    await key({ key: "Enter" });
    expect(button("Enter").disabled).toBe(true);
    expect(sendButton().disabled).toBe(true);
    await key({ key: "Enter" });
    expect(posts).toHaveLength(1);
    await act(async () => prompt.resolve({}));
    expect(button("Enter").disabled).toBe(false);
    expect(sendButton().disabled).toBe(false);
  });

  it("keeps the draft per session until it is sent, and guards the terminal while there is one", async () => {
    const prompt = deferred<unknown>();
    reply = () => prompt.promise;
    await show();
    expect(inputPlugin.terminalGuard!(session)).toBeUndefined();
    await fill("half written");
    expect(localStorage.getItem("agentop.input.draft.one")).toBe("half written");
    expect(inputPlugin.terminalGuard!(session)).toBe("Input bar has a saved draft");
    act(() => root.unmount());
    root = createRoot(host);
    await show();
    expect(box().value).toBe("half written");

    await key({ key: "Enter" });
    await act(async () => prompt.reject(new Error("The agent did not take the prompt.")));
    expect(box().value).toBe("half written");
    expect(host.querySelector(".input-error")!.textContent).toBe("The agent did not take the prompt.");
    expect(inputPlugin.terminalGuard!(session)).toBe("Input bar has a saved draft");

    reply = () => Promise.resolve({});
    await key({ key: "Enter" });
    expect(box().value).toBe("");
    expect(localStorage.getItem("agentop.input.draft.one")).toBeNull();
    expect(inputPlugin.terminalGuard!(session)).toBeUndefined();
  });
});
