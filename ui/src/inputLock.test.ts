import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it } from "vitest";
import type { Session } from "./api/client";
import { InputLock } from "./components/InputLock";
import { ExitedCurtain, SessionBanner } from "./components/MainArea";
import { inputLocked, useInputLock } from "./inputLock";
import { UI_PLUGINS } from "./plugins/registry";
import { useApp } from "./store";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const original = useApp.getState();
const inputSwitch = UI_PLUGINS.input.terminalInputSwitch!;
const barSelected = () => inputSwitch.action().stamp === "true";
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
  if (barSelected()) inputSwitch.toggle();
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  act(() => useApp.setState(original));
  inputSwitch.select();
});

it("starts a generic guarded session locked, explicitly unlocks into the input bar, and can relock", () => {
  const guarded = session("guarded-toggle", "guarded");
  show(guarded);
  expect(host.querySelector("textarea")?.disabled).toBe(true);
  expect(host.textContent).toContain("please talk to Paxton");
  expect(inputLocked("host-a", guarded)).toBe(true);
  act(() => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
  expect(inputLocked("host-a", guarded)).toBe(false);
  expect(barSelected()).toBe(true);
  expect(host.querySelector('[role="switch"]')?.getAttribute("aria-checked")).toBe("true");
  act(() => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
  expect(inputLocked("host-a", guarded)).toBe(true);
  expect(host.querySelector("textarea")?.disabled).toBe(true);
});

it.each(["Fox", "Worker"])("keeps %s locked without an unlock control", (role) => {
  const locked = session(role, "locked");
  show(locked);
  expect(host.querySelector("textarea")?.disabled).toBe(true);
  expect(host.querySelector('[role="switch"]')).toBeNull();
  expect(inputLocked("host-a", locked)).toBe(true);
  expect(inputLocked("host-a", session("Paxton", "normal"))).toBe(false);
  expect(inputLocked("host-a", session("unrelated Fox", "normal"))).toBe(false);
});

it("honors reconciliation to locked even if the guarded switch was already open", () => {
  const guarded = session("reconciled-fox", "guarded");
  show(guarded);
  act(() => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
  const locked = { ...guarded, human_input: "locked" } as const;
  show(locked);
  expect(inputLocked("host-a", locked)).toBe(true);
  expect(host.querySelector("textarea")?.disabled).toBe(true);
  expect(host.querySelector('[role="switch"]')).toBeNull();
});

it("scopes a guarded session's unlock to its connection and session creation identity", () => {
  const guarded = session("guarded-scope", "guarded");
  show(guarded);
  act(() => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
  expect(inputLocked("host-a", guarded)).toBe(false);
  expect(inputLocked("host-b", guarded)).toBe(true);
  expect(inputLocked("host-a", { ...guarded, created_at: 2 })).toBe(true);
  act(() => useApp.setState({ activeId: "host-b" }));
  expect(host.querySelector("textarea")?.disabled).toBe(true);
});

it("offers no unguarded Resume or Try again for a Relay-protected session, only for ordinary ones", () => {
  const ended = (id: string, human_input: Session["human_input"], status: Session["status"]) =>
    ({ ...session(id, human_input), tool: "claude", session_id: `agent-${id}`, cwd: "/w", status, error: "failed" }) as Session;
  const buttons = () => [...host.querySelectorAll("button")].map((button) => button.textContent);
  for (const policy of ["locked", "guarded"] as const) {
    act(() => root.render(createElement(ExitedCurtain, { session: ended("w", policy, "exited") })));
    expect(buttons()).toEqual(["Close session"]);
    act(() => root.render(createElement(SessionBanner, { session: ended("w", policy, "failed") })));
    expect(buttons()).toEqual(["Dismiss"]);
  }
  act(() => root.render(createElement(ExitedCurtain, { session: ended("p", "normal", "exited") })));
  expect(buttons()).toEqual(["Resume", "Close session"]);
  act(() => root.render(createElement(SessionBanner, { session: ended("p", "normal", "failed") })));
  expect(buttons()).toEqual(["Try again", "Dismiss"]);
});

it("shows why a start failed, and offers Try again only when nothing of it can still start", () => {
  const failed = (confirmed: boolean) =>
    ({
      ...session("f", "normal"),
      tool: "claude",
      cwd: "/w",
      status: "failed",
      error: "The shell was not ready within 90s",
      failure: {
        reason: "shell_not_ready",
        confirmed,
        why: "The launch was withdrawn before the shell read it.",
        message: "The shell was not ready within 90s",
        evidence: { stage: "shell", seconds: { shell: 90 }, slow: [{ name: "pyenv-rehash", seconds: 89 }], remedies: ["remove ~/.pyenv/shims/.pyenv-shim"], screen: ["$ "] },
      },
    }) as Session;
  const buttons = () => [...host.querySelectorAll("button")].map((button) => button.textContent);
  act(() => root.render(createElement(SessionBanner, { session: failed(true) })));
  expect(buttons()).toEqual(["Try again", "Dismiss"]);
  const text = host.textContent ?? "";
  expect(text).toContain("withdrawn");
  expect(text).toContain("pyenv-rehash (89s)");
  expect(text).toContain("pyenv-shim");
  act(() => root.render(createElement(SessionBanner, { session: failed(false) })));
  expect(buttons()).toEqual(["Dismiss"]);
  expect(host.textContent).toContain("It may still start");
});
