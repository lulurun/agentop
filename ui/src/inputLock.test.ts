import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it } from "vitest";
import type { Session } from "./api/client";
import { InputLock } from "./components/InputLock";
import { inputLocked, useInputLock } from "./inputLock";
import { modeStore } from "./plugins/input/state";
import { useApp } from "./store";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const original = useApp.getState();
let host: HTMLDivElement;
let root: ReturnType<typeof createRoot>;
const session = (id: string, human_input: Session["human_input"]) => ({
  id, human_input, created_at: 1, display_name: id, human_input_notice: "For new requests, please talk to Paxton.",
}) as Session;
function Guard({ session }: { session: Session }) {
  return createElement(InputLock, { session, guard: useInputLock(session) });
}
const show = (session: Session) => act(() => root.render(createElement(Guard, { session })));

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  act(() => useApp.setState({ activeId: "host-a" }));
  modeStore.set("terminal");
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  act(() => useApp.setState(original));
  modeStore.set("bar");
});

it("starts Fox locked, explicitly unlocks into the input bar, and can relock", () => {
  const fox = session("fox-toggle", "guarded");
  show(fox);
  expect(host.querySelector("textarea")?.disabled).toBe(true);
  expect(host.textContent).toContain("please talk to Paxton");
  expect(inputLocked("host-a", fox)).toBe(true);
  act(() => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
  expect(inputLocked("host-a", fox)).toBe(false);
  expect(modeStore.snapshot()).toBe("bar");
  expect(host.querySelector('[role="switch"]')?.getAttribute("aria-checked")).toBe("true");
  act(() => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
  expect(inputLocked("host-a", fox)).toBe(true);
  expect(host.querySelector("textarea")?.disabled).toBe(true);
});

it("keeps Workers locked without an unlock control and leaves ordinary sessions unlocked", () => {
  const worker = session("worker", "locked");
  show(worker);
  expect(host.querySelector("textarea")?.disabled).toBe(true);
  expect(host.querySelector('[role="switch"]')).toBeNull();
  expect(inputLocked("host-a", worker)).toBe(true);
  expect(inputLocked("host-a", session("Paxton", "normal"))).toBe(false);
  expect(inputLocked("host-a", session("unrelated Fox", "normal"))).toBe(false);
});

it("scopes Fox's unlock to its connection and session creation identity", () => {
  const fox = session("fox-scope", "guarded");
  show(fox);
  act(() => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
  expect(inputLocked("host-a", fox)).toBe(false);
  expect(inputLocked("host-b", fox)).toBe(true);
  expect(inputLocked("host-a", { ...fox, created_at: 2 })).toBe(true);
  act(() => useApp.setState({ activeId: "host-b" }));
  expect(host.querySelector("textarea")?.disabled).toBe(true);
});
