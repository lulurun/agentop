import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Select, SelectLabel, type SelectChoice, type SelectProps } from "./Select";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;
const calls: string[] = [];

const FRUIT: SelectChoice[] = [
  { value: "", label: "All" },
  { value: "apple", label: "Apple" },
  { value: "apricot", label: "Apricot", disabled: true },
  { value: "banana", label: "Banana" },
  { value: "blueberry", label: "Blueberry" },
  { value: "cherry", label: "Cherry" },
];

beforeEach(() => {
  calls.length = 0;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
});

const render = (props: Partial<SelectProps> = {}) =>
  act(() => {
    root.render(createElement(Select, { value: "", options: FRUIT, onChange: (v: string) => calls.push(v), "aria-label": "Fruit", ...props }));
  });
const trigger = () => host.querySelector<HTMLButtonElement>('[role="combobox"]')!;
const popup = () => host.querySelector('[role="listbox"]');
const options = () => [...host.querySelectorAll<HTMLElement>('[role="option"]')];
const labels = () => options().map((o) => `${o.dataset.value}=${o.textContent}`);
const activeId = () => trigger().getAttribute("aria-activedescendant");
const activeLabel = () => document.getElementById(activeId()!)?.textContent;
const key = (k: string, init: KeyboardEventInit = {}) => {
  const event = new KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true, ...init });
  act(() => void trigger().dispatchEvent(event));
  return event;
};
const type = (text: string) => [...text].forEach((c) => key(c));

it("is a labelled combobox that shows the selected label, with no list while closed", () => {
  render({ value: "banana" });
  const t = trigger();
  expect(t.tagName).toBe("BUTTON");
  expect(t.getAttribute("type")).toBe("button");
  expect(t.getAttribute("aria-haspopup")).toBe("listbox");
  expect(t.getAttribute("aria-expanded")).toBe("false");
  expect(t.getAttribute("aria-label")).toBe("Fruit");
  expect(t.getAttribute("aria-required")).toBeNull();
  expect(t.dataset.value).toBe("banana");
  expect(t.textContent).toBe("Banana");
  expect(t.getAttribute("aria-controls")).toBeNull();
  expect(popup()).toBeNull();
});

it("names the combobox and its list from a labelling element", () => {
  act(() =>
    root.render(
      createElement("div", null, createElement("span", { id: "l" }, "CLI"), createElement(Select, { value: "", options: FRUIT, onChange: () => undefined, labelledBy: "l" })),
    ),
  );
  expect(trigger().getAttribute("aria-labelledby")).toBe("l");
  act(() => trigger().click());
  expect(popup()!.getAttribute("aria-labelledby")).toBe("l");
});

it("opens with the roles, selected state and values of its options", () => {
  render({ value: "banana", required: true });
  act(() => trigger().click());
  expect(trigger().getAttribute("aria-expanded")).toBe("true");
  expect(trigger().getAttribute("aria-required")).toBe("true");
  expect(trigger().getAttribute("aria-controls")).toBe(popup()!.id);
  expect(labels()).toEqual(["=All", "apple=Apple", "apricot=Apricot", "banana=Banana", "blueberry=Blueberry", "cherry=Cherry"]);
  expect(options().map((o) => o.getAttribute("aria-selected"))).toEqual(["false", "false", "false", "true", "false", "false"]);
  expect(options()[2].getAttribute("aria-disabled")).toBe("true");
  expect(options()[1].getAttribute("aria-disabled")).toBeNull();
  expect(activeLabel()).toBe("Banana");
  expect(document.activeElement).toBe(trigger());
});

it("opens on Enter, Space, either vertical arrow and Alt+ArrowDown, on the selected option, else the first enabled", () => {
  for (const [k, init] of [["Enter"], [" "], ["ArrowDown"], ["ArrowUp"], ["ArrowDown", { altKey: true }]] as [string, KeyboardEventInit?][]) {
    render({ value: "cherry" });
    const event = key(k, init);
    expect(event.defaultPrevented).toBe(true);
    expect(trigger().getAttribute("aria-expanded")).toBe("true");
    expect(activeLabel()).toBe("Cherry");
    key("Escape");
  }
  render({ value: "missing" });
  key("Enter");
  expect(activeLabel()).toBe("All");
});

it("opens on the first or last enabled option with Home and End", () => {
  render({ value: "banana" });
  key("End");
  expect(activeLabel()).toBe("Cherry");
  key("Escape");
  key("Home");
  expect(activeLabel()).toBe("All");
  expect(calls).toEqual([]);
});

it("moves with the arrows, Home, End and pages, skipping disabled options, without wrapping, and without committing", () => {
  render({ value: "apple" });
  key("Enter");
  key("ArrowDown");
  expect(activeLabel()).toBe("Banana");
  key("ArrowUp");
  expect(activeLabel()).toBe("Apple");
  key("ArrowUp");
  key("ArrowUp");
  expect(activeLabel()).toBe("All");
  key("End");
  key("ArrowDown");
  expect(activeLabel()).toBe("Cherry");
  key("PageUp");
  expect(activeLabel()).toBe("All");
  key("PageDown");
  expect(activeLabel()).toBe("Cherry");
  expect(calls).toEqual([]);
  expect(trigger().getAttribute("aria-expanded")).toBe("true");
});

it("commits with Enter, Space and Alt+ArrowUp, closes, and keeps focus on the trigger", () => {
  for (const [k, init] of [["Enter"], [" "], ["ArrowUp", { altKey: true }]] as [string, KeyboardEventInit?][]) {
    calls.length = 0;
    render({ value: "" });
    key("Enter");
    key("ArrowDown");
    key(k, init);
    expect(calls).toEqual(["apple"]);
    expect(popup()).toBeNull();
    expect(trigger().getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(trigger());
  }
});

it("dispatches once, and only when the value changed", () => {
  render({ value: "apple" });
  key("Enter");
  key("Enter");
  expect(calls).toEqual([]);
  key("Enter");
  act(() => options()[3].click());
  expect(calls).toEqual(["banana"]);
  expect(popup()).toBeNull();
});

it("cancels with Escape without committing, and keeps that Escape from reaching anything above", () => {
  const above = vi.fn();
  const watch = (event: KeyboardEvent) => event.key === "Escape" && above();
  window.addEventListener("keydown", watch);
  render({ value: "apple" });
  key("Enter");
  key("ArrowDown");
  const event = key("Escape");
  expect(event.defaultPrevented).toBe(true);
  expect(above).not.toHaveBeenCalled();
  expect(popup()).toBeNull();
  expect(calls).toEqual([]);
  expect(document.activeElement).toBe(trigger());
  key("Escape");
  expect(above).toHaveBeenCalledTimes(1);
  window.removeEventListener("keydown", watch);
});

it("cancels with Tab and lets the focus move on", () => {
  render({ value: "apple" });
  key("Enter");
  key("ArrowDown");
  const event = key("Tab");
  expect(event.defaultPrevented).toBe(false);
  expect(popup()).toBeNull();
  expect(calls).toEqual([]);
  key("Tab", { shiftKey: true });
  expect(calls).toEqual([]);
});

it("finds an option by typing, cycles on a repeated letter, extends with Space, and does not commit", () => {
  render({ value: "" });
  key("b");
  expect(trigger().getAttribute("aria-expanded")).toBe("true");
  expect(activeLabel()).toBe("Banana");
  key("b");
  expect(activeLabel()).toBe("Blueberry");
  key("b");
  expect(activeLabel()).toBe("Banana");
  expect(calls).toEqual([]);
  key("Escape");
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(Date.now() + 1000);
  type("ch");
  vi.useRealTimers();
  expect(activeLabel()).toBe("Cherry");
  expect(calls).toEqual([]);
});

it("takes Space as part of a typed prefix, else as a commit", () => {
  render({ value: "", options: [{ value: "a", label: "Alpha" }, { value: "ny", label: "New York" }, { value: "nt", label: "Newt" }] });
  key("Enter");
  type("new");
  key(" ");
  key("y");
  expect(activeLabel()).toBe("New York");
  expect(calls).toEqual([]);
  vi.useFakeTimers();
  vi.setSystemTime(Date.now() + 1000);
  key(" ");
  vi.useRealTimers();
  expect(calls).toEqual(["ny"]);
});

it("skips disabled options in typing, and ignores typing with a modifier", () => {
  render({ value: "" });
  key("a");
  expect(activeLabel()).toBe("Apple");
  key("a");
  expect(activeLabel()).toBe("All");
  key("Escape");
  const event = key("c", { ctrlKey: true });
  expect(event.defaultPrevented).toBe(false);
  expect(popup()).toBeNull();
});

it("accepts the empty string as a value, and numeric strings as they come", () => {
  render({ value: "7", options: [{ value: "", label: "All CLIs" }, { value: "7", label: "7 days" }, { value: "30", label: "30 days" }] });
  expect(trigger().textContent).toBe("7 days");
  key("Enter");
  key("ArrowUp");
  key("Enter");
  expect(calls).toEqual([""]);
  render({ value: "", options: [{ value: "", label: "All CLIs" }, { value: "7", label: "7 days" }] });
  expect(trigger().dataset.value).toBe("");
  expect(trigger().textContent).toBe("All CLIs");
});

it("shows nothing for a value not in the list, and still opens on the first enabled option", () => {
  render({ value: "gone" });
  expect(trigger().textContent).toBe("");
  key("Enter");
  expect(activeLabel()).toBe("All");
});

it("does not open, nor dispatch, when disabled", () => {
  render({ disabled: true });
  expect(trigger().disabled).toBe(true);
  act(() => trigger().click());
  expect(popup()).toBeNull();
  render({ options: [{ value: "a", label: "A", disabled: true }] });
  key("Enter");
  expect(popup()).toBeNull();
});

it("never commits a disabled option", () => {
  render({ value: "apple" });
  key("Enter");
  act(() => options()[2].click());
  expect(calls).toEqual([]);
  expect(trigger().getAttribute("aria-expanded")).toBe("true");
});

it("keeps its groups with their names, and lists options in order", () => {
  render({
    value: "",
    options: [
      { value: "", label: "Choose a scenario", disabled: true },
      { label: "Scenarios", options: [{ value: "shelf/a", label: "A" }, { value: "shelf/b", label: "B" }] },
      { label: "Older scenarios", options: [{ value: "old/c", label: "C" }] },
    ],
    required: true,
  });
  key("Enter");
  const groups = [...host.querySelectorAll('[role="group"]')];
  expect(groups.map((g) => document.getElementById(g.getAttribute("aria-labelledby")!)!.textContent)).toEqual(["Scenarios", "Older scenarios"]);
  expect(groups.map((g) => [...g.querySelectorAll('[role="option"]')].map((o) => (o as HTMLElement).dataset.value))).toEqual([["shelf/a", "shelf/b"], ["old/c"]]);
  expect(labels()).toEqual(["=Choose a scenario", "shelf/a=A", "shelf/b=B", "old/c=C"]);
  expect(activeLabel()).toBe("A");
  key("End");
  key("Enter");
  expect(calls).toEqual(["old/c"]);
});

it("keeps the active option when the options change while open, else moves to the nearest enabled one", () => {
  const items = (...values: string[]) => values.map((v) => ({ value: v, label: v.toUpperCase() }));
  render({ value: "a", options: items("a", "b", "c", "d") });
  key("Enter");
  key("ArrowDown");
  key("ArrowDown");
  expect(activeLabel()).toBe("C");
  render({ value: "a", options: items("x", "a", "b", "c", "d") });
  expect(activeLabel()).toBe("C");
  render({ value: "a", options: items("x", "a", "b", "d") });
  expect(["B", "D"]).toContain(activeLabel());
  render({ value: "a", options: [...items("x", "a"), { value: "b", label: "B", disabled: true }, ...items("d")] });
  expect(["A", "D"]).toContain(activeLabel());
  expect(calls).toEqual([]);
});

it("closes without committing when it becomes disabled, loses its options, or its trigger is hidden", () => {
  render();
  key("Enter");
  render({ disabled: true });
  expect(popup()).toBeNull();
  render({ disabled: false });
  key("Enter");
  render({ options: [] });
  expect(popup()).toBeNull();
  render();
  key("Enter");
  vi.spyOn(trigger(), "getClientRects").mockReturnValue([] as unknown as DOMRectList);
  act(() => void window.dispatchEvent(new Event("resize")));
  expect(popup()).toBeNull();
  expect(calls).toEqual([]);
});

it("removes its popup and listeners when unmounted open", () => {
  const add = vi.spyOn(window, "addEventListener");
  const remove = vi.spyOn(window, "removeEventListener");
  render();
  key("Enter");
  const added = add.mock.calls.map(([name]) => name);
  expect(added).toContain("resize");
  act(() => root.render(null));
  expect(document.querySelector('[role="listbox"]')).toBeNull();
  const removed = remove.mock.calls.map(([name]) => name);
  for (const name of new Set(added)) expect(removed).toContain(name);
  root = createRoot(host);
});

it("keeps one popup open at a time", () => {
  act(() =>
    root.render(
      createElement("div", null,
        createElement(Select, { value: "", options: FRUIT, onChange: () => undefined, "aria-label": "One" }),
        createElement(Select, { value: "", options: FRUIT, onChange: () => undefined, "aria-label": "Two" })),
    ),
  );
  const [one, two] = [...host.querySelectorAll<HTMLButtonElement>('[role="combobox"]')];
  act(() => one.click());
  expect(host.querySelectorAll('[role="listbox"]').length).toBe(1);
  act(() => two.click());
  expect(host.querySelectorAll('[role="listbox"]').length).toBe(1);
  expect(one.getAttribute("aria-expanded")).toBe("false");
  expect(two.getAttribute("aria-expanded")).toBe("true");
});

it("closes on a click on its layer without committing, and keeps focus presses on options from moving focus", () => {
  render({ value: "apple" });
  act(() => trigger().click());
  const press = new Event("pointerdown", { bubbles: true, cancelable: true });
  act(() => void options()[3].dispatchEvent(press));
  expect(press.defaultPrevented).toBe(true);
  act(() => host.querySelector<HTMLElement>(".select-layer")!.click());
  expect(popup()).toBeNull();
  expect(calls).toEqual([]);
});

it("toggles from the trigger, and follows the keyboard's active option with the mouse", () => {
  render({ value: "apple" });
  act(() => trigger().click());
  const move = new Event("pointermove", { bubbles: true });
  Object.defineProperty(move, "pointerType", { value: "mouse" });
  act(() => void options()[4].dispatchEvent(move));
  expect(activeLabel()).toBe("Blueberry");
  act(() => trigger().click());
  expect(popup()).toBeNull();
});

it("uses a popover layer inside the page, not a portal, and falls back to a fixed layer without popover", () => {
  const shown = vi.fn();
  (HTMLElement.prototype as { showPopover?: () => void }).showPopover = shown;
  try {
    render();
    key("Enter");
    const layer = host.querySelector(".select-layer")!;
    expect(layer.getAttribute("popover")).toBe("manual");
    expect(host.contains(layer)).toBe(true);
    expect(layer.querySelector('[role="listbox"]')).not.toBeNull();
    expect(shown).toHaveBeenCalledTimes(1);
  } finally {
    delete (HTMLElement.prototype as { showPopover?: () => void }).showPopover;
  }
  key("Escape");
  render();
  key("Enter");
  expect(popup()).not.toBeNull();
});

it("positions the list inside the visual viewport, flipping above when there is more room", () => {
  Object.defineProperty(window, "innerHeight", { value: 600, configurable: true });
  Object.defineProperty(window, "innerWidth", { value: 400, configurable: true });
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(200);
  render();
  vi.spyOn(trigger(), "getBoundingClientRect").mockReturnValue({ left: 380, right: 400, top: 500, bottom: 530, width: 20, height: 30, x: 380, y: 500, toJSON() {} });
  key("Enter");
  const list = host.querySelector<HTMLElement>(".select-list")!;
  expect(list.style.minWidth).toBe("20px");
  expect(parseFloat(list.style.maxHeight)).toBeLessThanOrEqual(320);
  expect(parseFloat(list.style.top)).toBeLessThan(500);
  expect(parseFloat(list.style.left)).toBeLessThanOrEqual(400 - 8);
});

it("passes the variant, compact, font, class and autofocus through", () => {
  render({ variant: "ghost", compact: true, systemFont: true, className: "feature-switch", "data-autofocus": true });
  const t = trigger();
  expect(t.dataset.variant).toBe("ghost");
  expect(t.hasAttribute("data-compact")).toBe(true);
  expect(t.classList.contains("select-system-font")).toBe(true);
  expect(t.classList.contains("feature-switch")).toBe(true);
  expect(t.hasAttribute("data-autofocus")).toBe(true);
  key("Enter");
  expect(host.querySelector(".select-layer")!.classList.contains("select-system-font")).toBe(true);
});

it("opens when its label is clicked, exactly once", () => {
  const ref = { current: null as HTMLButtonElement | null };
  act(() =>
    root.render(
      createElement("div", null,
        createElement(SelectLabel, { id: "lab", target: ref, children: "Since" }),
        createElement(Select, { value: "", options: FRUIT, onChange: () => undefined, labelledBy: "lab", ref: (node: HTMLButtonElement | null) => void (ref.current = node) })),
    ),
  );
  act(() => host.querySelector<HTMLElement>("#lab")!.click());
  expect(host.querySelectorAll('[role="listbox"]').length).toBe(1);
  expect(trigger().getAttribute("aria-expanded")).toBe("true");
  expect(document.activeElement).toBe(trigger());
});

it("a compact trigger holds every label, hidden, so it is as wide as the longest option; a full-width one holds none", () => {
  render({ compact: true });
  const sizer = trigger().querySelector(".select-sizer")!;
  expect(sizer.getAttribute("aria-hidden")).toBe("true");
  expect([...sizer.children].map((c) => c.textContent)).toEqual(["All", "Apple", "Apricot", "Banana", "Blueberry", "Cherry"]);
  expect(trigger().getAttribute("aria-label")).toBe("Fruit");
  render({ compact: false });
  expect(trigger().querySelector(".select-sizer")).toBeNull();
});
