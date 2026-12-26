/** What the layout's keys and the header's buttons do (docs/0_10_ui.md, Keys), shared with the command palette. */
import { selectedSession } from "./components/MainArea";
import { featuresFor } from "./features";
import { keyHint, layoutAction, type LayoutAction, type PanelOrArea } from "./hotkeys";
import { inputLocked } from "./inputLock";
import { keyIsHeld, togglePalette, usePalette } from "./palette/open";
import { guarded } from "./plugins/guarded";
import { UI_PLUGINS } from "./plugins/registry";
import { currentFeature, layoutOf, layoutReady, panelsOf, useApp } from "./store";
import { visibleTab, type Area } from "./tabs";

/** Below this the side panels are overlays, at a width of their own, and one area shows (styles.css). */
export const OVERLAYS = 900;

const FOCUSABLE = 'textarea:not([disabled]), input:not([disabled]), select:not([disabled]), button:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])';

/** Give the keyboard to a panel or area: a terminal's input if it shows one, else its first control. */
export function focusInside(target: PanelOrArea) {
  const root =
    target === "left-panel" ? document.querySelector<HTMLElement>(".sidebar")
    : target === "right-panel" ? document.querySelector<HTMLElement>(".details")
    : document.querySelector<HTMLElement>(`.workbench:not([hidden]) .tab-group[data-area="${target === "left-area" ? "left" : "right"}"] .tab-body`);
  if (!root) return;
  const visible = (el: HTMLElement) => !el.closest("[hidden]") && el.getClientRects().length > 0;
  const terminal = [...root.querySelectorAll<HTMLElement>(".xterm-helper-textarea")].find(visible);
  const first = terminal ?? [...root.querySelectorAll<HTMLElement>(FOCUSABLE)].find(visible);
  (first ?? root).focus();
}

/** After the store's change is drawn. */
export const afterDraw = (run: () => void) => requestAnimationFrame(() => requestAnimationFrame(run));

export function runLayoutKey(event: KeyboardEvent) {
  const action = layoutAction(event);
  if (!action) return;
  event.preventDefault();
  event.stopPropagation();
  if (action.do === "palette") {
    // Opening would end a composition, and so type it into the terminal.
    if (!event.repeat && !event.isComposing && !keyIsHeld(event.code)) togglePalette(event.code);
  } else if (!usePalette.getState().open) runLayoutAction(action);
}

export function runLayoutAction(action: Exclude<LayoutAction, { do: "palette" }>) {
  const app = useApp.getState();
  const linked = app.link.state === "connected" || app.link.state === "reconnecting";
  const features = featuresFor(app.plugins);
  const feature = currentFeature(app);
  const here = features.find((f) => f.id === feature);
  const layout = layoutOf(app);
  switch (action.do) {
    case "connections":
      app.setSwitcherOpen(!app.switcherOpen);
      return;
    case "settings":
      app.setDialog(app.dialog === "settings" ? null : "settings");
      return;
  }
  if (!linked) return;
  switch (action.do) {
    case "toggle-input":
      if (inputLocked(app.activeId, selectedSession(app))) break;
      for (const [plugin, ui] of Object.entries(UI_PLUGINS)) guarded(plugin, "input toggle", () => ui.terminalInputSwitch?.toggle(), undefined);
      break;
    case "toggle-left":
      if (here?.left) app.toggleLeft();
      break;
    case "toggle-right":
      if (here?.right) app.toggleRight();
      break;
    case "toggle-area": {
      const docked = window.innerWidth >= OVERLAYS;
      if (!areaToggle(parseAreas(areasKey(app)), action.area, docked, linked).disabled) runAreaToggle(action.area, docked);
      break;
    }
    case "feature": {
      const target = features[action.index];
      if (target) app.setFeature(target.id);
      break;
    }
    case "focus": {
      const { target } = action;
      if (target === "left-panel" || target === "right-panel") {
        const left = target === "left-panel";
        if (!(left ? here?.left : here?.right)) break;
        const panels = panelsOf(app);
        if (!(left ? panels.leftOpen : panels.rightOpen)) (left ? app.toggleLeft : app.toggleRight)();
      } else {
        const area = target === "left-area" ? "left" : "right";
        if (!layout[area]) break;
        app.focusArea(feature, area);
      }
      afterDraw(() => focusInside(target));
      break;
    }
    case "tab":
      if (!visibleTab(layout) || !layout[layout.focused]!.tabs[action.index]) break;
      app.activateTabAt(action.index);
      afterDraw(() => focusInside(layout.focused === "left" ? "left-area" : "right-area"));
      break;
    case "close-tab":
      app.closeActiveTab();
      break;
  }
}

type AreaState = "absent" | "hidden" | "shown";
type Areas = { left: AreaState; right: AreaState; focused: Area };

/** The middle panel's two areas as the header's toggles see them, as one string so the store's other changes don't draw them again. */
export function areasKey(s: ReturnType<typeof useApp.getState>): string {
  const feature = currentFeature(s);
  if (!layoutReady(s, feature)) return "";
  const layout = layoutOf(s, feature);
  const of = (area: Area) => (!layout[area] ? "absent" : layout[area]!.hidden ? "hidden" : "shown");
  return `${of("left")} ${of("right")} ${layout.focused}`;
}

export function parseAreas(key: string): Areas | null {
  if (!key) return null;
  const [left, right, focused] = key.split(" ") as [AreaState, AreaState, Area];
  return { left, right, focused };
}

/** What an area toggle shows and whether it can be used, by its own area alone; its click and its key both go by this. */
export function areaToggle(areas: Areas | null, area: Area, docked: boolean, linked: boolean) {
  const name = area === "left" ? "left area" : "right area";
  const state = linked && areas ? areas[area] : "absent";
  // On a narrow screen the middle panel draws only the active area of two.
  const showing = state === "shown" && (docked || areas!.focused === area);
  const key = keyHint(area === "left" ? "8" : "9");
  const title = state === "absent" ? `No tabs in the ${name}` : `${showing ? "Hide" : "Show"} the ${name} (${key})`;
  return { name, showing, disabled: state === "absent", title };
}

export function runAreaToggle(area: Area, docked: boolean) {
  const app = useApp.getState();
  const { showing } = areaToggle(parseAreas(areasKey(app)), area, docked, true);
  if (docked || showing) app.toggleArea(area);
  else app.focusArea(currentFeature(app), area);
  afterDraw(() => keepKeyboard(area));
}

/** A hide or a show must not leave the keyboard on something that is gone: it goes to the area shown, or back to the toggle. */
function keepKeyboard(area: Area) {
  const active = document.activeElement;
  if (active && active !== document.body && !active.closest("[hidden]")) return;
  const focused = document.querySelector<HTMLElement>(".workbench:not([hidden]) .tab-group[data-focused]");
  if (focused) focusInside(focused.dataset.area === "left" ? "left-area" : "right-area");
  else document.querySelector<HTMLElement>(`.header-tools [data-area-toggle="${area}"]`)?.focus();
}
