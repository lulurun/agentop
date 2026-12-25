import { afterEach, describe, expect, it } from "vitest";
import { featureKey, layoutAction } from "./hotkeys";
import { loadSettings, saveSettings } from "./settings";

const key = (code: string, mods: Partial<KeyboardEventInit> = { ctrlKey: true, shiftKey: true }) => new KeyboardEvent("keydown", { code, ...mods });

describe("layout keys", () => {
  it("number the header's controls from the left, 1 to 0", () => {
    expect(layoutAction(key("Digit1"))).toEqual({ do: "toggle-left" });
    expect(layoutAction(key("Digit2"))).toEqual({ do: "connections" });
    expect(layoutAction(key("Digit3"))).toEqual({ do: "feature", index: 0 });
    expect(layoutAction(key("Digit6"))).toEqual({ do: "feature", index: 3 });
    expect(layoutAction(key("Digit7"))).toEqual({ do: "settings" });
    expect(layoutAction(key("Digit8"))).toEqual({ do: "toggle-area", area: "left" });
    expect(layoutAction(key("Digit9"))).toEqual({ do: "toggle-area", area: "right" });
    expect(layoutAction(key("Digit0"))).toEqual({ do: "toggle-right" });
  });

  it("give keys to the first four features only", () => {
    expect([0, 1, 2, 3, 4].map(featureKey)).toEqual(["Ctrl+Shift+3", "Ctrl+Shift+4", "Ctrl+Shift+5", "Ctrl+Shift+6", undefined]);
  });

  it("focus with Q W E R, pick tabs with A to K, close with L", () => {
    expect(layoutAction(key("KeyQ"))).toEqual({ do: "focus", target: "left-panel" });
    expect(layoutAction(key("KeyE"))).toEqual({ do: "focus", target: "right-area" });
    expect(layoutAction(key("KeyA"))).toEqual({ do: "tab", index: 0 });
    expect(layoutAction(key("KeyK"))).toEqual({ do: "tab", index: 7 });
    expect(layoutAction(key("KeyM"))).toEqual({ do: "toggle-input" });
    expect(layoutAction(key("KeyL"))).toEqual({ do: "close-tab" });
  });

  it("leave every other key alone", () => {
    expect(layoutAction(key("KeyC"))).toBeNull();
    expect(layoutAction(key("Slash"))).toBeNull();
    expect(layoutAction(key("KeyA", { ctrlKey: true }))).toBeNull();
    expect(layoutAction(key("KeyA", { ctrlKey: true, shiftKey: true, altKey: true }))).toBeNull();
  });
});

describe("the command palette's key", () => {
  afterEach(() => localStorage.clear());

  it("is Ctrl+Shift+O, and only that: Ctrl+O and the rest stay the terminal's", () => {
    expect(layoutAction(key("KeyO"))).toEqual({ do: "palette" });
    for (const mods of [{}, { ctrlKey: true }, { shiftKey: true }, { altKey: true }, { ctrlKey: true, shiftKey: true, metaKey: true }]) expect(layoutAction(key("KeyO", mods))).toBeNull();
    expect(layoutAction(key("KeyP"))).toBeNull();
  });

  it("can be changed or given up in Settings", () => {
    saveSettings({ ...loadSettings(), paletteKey: "KeyP" });
    expect(layoutAction(key("KeyP"))).toEqual({ do: "palette" });
    expect(layoutAction(key("KeyO"))).toBeNull();
    saveSettings({ ...loadSettings(), paletteKey: "none" });
    expect(layoutAction(key("KeyP"))).toBeNull();
    expect(layoutAction(key("KeyO"))).toBeNull();
  });
});
