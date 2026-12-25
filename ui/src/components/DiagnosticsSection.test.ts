import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError, type ServiceClient } from "../api/client";
import { report } from "../diagnosticsTest";
import { platform } from "../platform";
import { AreaHidden } from "../terminal/areaHidden";
import { DiagnosticsSection } from "./DiagnosticsSection";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;
let ask: ReturnType<typeof vi.fn>;

const show = (hidden = false) => act(async () => root.render(
  createElement(AreaHidden.Provider, { value: hidden }, createElement(DiagnosticsSection, { client }))));
const button = (name: string) => [...container.querySelectorAll("button")].find((b) => b.textContent === name);
const press = (name: string) => act(async () => button(name)!.click());
const pass = (time: number) => act(async () => { await vi.advanceTimersByTimeAsync(time); });
let client: ServiceClient;

beforeEach(async () => {
  vi.useFakeTimers();
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
  ask = vi.fn(async () => report());
  client = { diagnostics: ask } as unknown as ServiceClient;
  await show();
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("asks nothing until shown, then again only while on screen", async () => {
  await pass(20_000);
  expect(ask).toHaveBeenCalledTimes(0);
  await press("Show diagnostics");
  expect(ask).toHaveBeenCalledTimes(1);
  await pass(5_000);
  expect(ask).toHaveBeenCalledTimes(2);
  await show(true);
  await pass(60_000);
  expect(ask).toHaveBeenCalledTimes(2);
  await show(false);
  expect(ask).toHaveBeenCalledTimes(3);
  await press("Hide diagnostics");
  await pass(60_000);
  expect(ask).toHaveBeenCalledTimes(3);
});

it("says an older service has none, and stops asking", async () => {
  ask.mockRejectedValue(new ApiError(404, "Not Found"));
  await press("Show diagnostics");
  expect(container.querySelector("[role=alert]")!.textContent).toContain("this service is older");
  expect(button("Copy as text")).toBeUndefined();
  await pass(60_000);
  expect(ask).toHaveBeenCalledTimes(1);
});

it("keeps the last numbers when the service stops answering, and says so", async () => {
  await press("Show diagnostics");
  ask.mockRejectedValue(new Error("gone"));
  await pass(5_000);
  expect(container.querySelector("[role=alert]")!.textContent).toContain("These are the last numbers it gave");
  expect(container.textContent).toContain("100.0 MB");
});

it("copies the rows as text, and says when it can't", async () => {
  const copy = vi.spyOn(platform, "copyText").mockResolvedValue();
  await press("Show diagnostics");
  await press("Copy as text");
  expect(copy.mock.calls[0][0]).toContain("Memory: 100.0 MB");
  expect(container.querySelector("[role=status]")!.textContent).toBe("Copied");
  copy.mockRejectedValue(new Error("no"));
  await press("Copy as text");
  expect(container.querySelector("[role=status]")!.textContent).toBe("Couldn't copy it");
});
