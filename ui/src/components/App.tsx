import { modeStore } from "../plugins/input/state";
import { useEffect, useRef, useSyncExternalStore, type CSSProperties } from "react";
import { PluginPanel } from "../plugins/Slot";
import { keyHint, layoutAction, type PanelOrArea } from "../hotkeys";
import { currentFeature, layoutOf, layoutReady, panelsOf, useApp, widthsOf } from "../store";
import { visibleTab, type Area } from "../tabs";
import { DEFAULT_LEFT, DEFAULT_RIGHT, fitSides, MAX_SIDE, MIN_MIDDLE, MIN_SIDE } from "../sizes";
import { RegionBoundary } from "./ErrorBoundary";
import { Splitter } from "./Splitter";
import { watchThemeCommit } from "../theme/apply";
import { pluginOf, featuresFor } from "../features";
import { DetailsPanel } from "./DetailsPanel";
import { AddServiceDialog } from "./ServiceDialogs";
import { AppOutdated, ServiceSwitcher, UpdateBadge } from "./ServiceSwitcher";
import { MainArea, selectedSession } from "./MainArea";
import { inputLocked } from "../inputLock";
import { SettingsDialog } from "./SettingsDialog";
import { Sidebar } from "./Sidebar";
import { GearIcon, ToolbarIcon } from "./icons";
import { useFeatures, FeatureNav } from "./FeatureNav";

const FOCUSABLE = 'textarea:not([disabled]), input:not([disabled]), select:not([disabled]), button:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])';

/** Give the keyboard to a panel or area: a terminal's input if it shows one, else its first control. */
function focusInside(target: PanelOrArea) {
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
const afterDraw = (run: () => void) => requestAnimationFrame(() => requestAnimationFrame(run));

function runLayoutKey(event: KeyboardEvent) {
  const action = layoutAction(event);
  if (!action) return;
  event.preventDefault();
  event.stopPropagation();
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
      modeStore.set(modeStore.snapshot() === "bar" ? "terminal" : "bar");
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

const onResize = (notify: () => void) => {
  window.addEventListener("resize", notify);
  return () => window.removeEventListener("resize", notify);
};

/** The window's width, drawn again as it changes. */
export function useWindowWidth(): number {
  return useSyncExternalStore(onResize, () => window.innerWidth);
}

/** Below this the side panels are overlays, at a width of their own, and one area shows (styles.css). */
const OVERLAYS = 900;

const forcedColors = window.matchMedia?.("(forced-colors: active)");
const readChrome = () => {
  const style = getComputedStyle(document.documentElement);
  return `${style.getPropertyValue("--theme-panel-margin")} ${style.getPropertyValue("--theme-panel-gap")}`;
};
let chromeKey = "";
const onChrome = (notify: () => void) => {
  const update = () => {
    chromeKey = readChrome();
    notify();
  };
  chromeKey = readChrome();
  const unwatch = watchThemeCommit(update);
  window.addEventListener("resize", update);
  forcedColors?.addEventListener("change", update);
  return () => {
    unwatch();
    window.removeEventListener("resize", update);
    forcedColors?.removeEventListener("change", update);
  };
};

/** A floating theme's margin and gap as drawn now: 0 outside its media gate (styles.css). */
function usePanelChrome(): { margin: number; gap: number } {
  const [margin, gap] = useSyncExternalStore(onChrome, () => chromeKey).split(" ").map((value) => parseFloat(value) || 0);
  return { margin, gap };
}

type AreaState = "absent" | "hidden" | "shown";
type Areas = { left: AreaState; right: AreaState; focused: Area };

/** The middle panel's two areas as the header's toggles see them, as one string so the store's other changes don't draw them again. */
function areasKey(s: ReturnType<typeof useApp.getState>): string {
  const feature = currentFeature(s);
  if (!layoutReady(s, feature)) return "";
  const layout = layoutOf(s, feature);
  const of = (area: Area) => (!layout[area] ? "absent" : layout[area]!.hidden ? "hidden" : "shown");
  return `${of("left")} ${of("right")} ${layout.focused}`;
}

function parseAreas(key: string): Areas | null {
  if (!key) return null;
  const [left, right, focused] = key.split(" ") as [AreaState, AreaState, Area];
  return { left, right, focused };
}

/** What an area toggle shows and whether it can be used, by its own area alone; its click and its key both go by this. */
function areaToggle(areas: Areas | null, area: Area, docked: boolean, linked: boolean) {
  const name = area === "left" ? "left area" : "right area";
  const state = linked && areas ? areas[area] : "absent";
  // On a narrow screen the middle panel draws only the active area of two.
  const showing = state === "shown" && (docked || areas!.focused === area);
  const key = keyHint(area === "left" ? "8" : "9");
  const title = state === "absent" ? `No tabs in the ${name}` : `${showing ? "Hide" : "Show"} the ${name} (${key})`;
  return { name, showing, disabled: state === "absent", title };
}

function runAreaToggle(area: Area, docked: boolean) {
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

/** The toggle of one area of the middle panel. Where only one area fits, it also picks the area shown. */
function AreaToggle({ area, docked, linked }: { area: Area; docked: boolean; linked: boolean }) {
  const areas = parseAreas(useApp(areasKey));
  const { name, showing, disabled, title } = areaToggle(areas, area, docked, linked);
  return (
    <button
      type="button"
      className="icon"
      data-area-toggle={area}
      aria-label={`Toggle ${name}`}
      aria-pressed={showing}
      title={title}
      disabled={disabled}
      onClick={() => runAreaToggle(area, docked)}
    >
      <ToolbarIcon side={area === "left" ? "mid-left" : "mid-right"} filled={showing} />
    </button>
  );
}

let started: Promise<void> | undefined;

/** Retry after an app-level failure draws App again: the connections and sockets it opened must not be opened twice. */
function initOnce(): Promise<void> {
  started ??= useApp.getState().init().catch((error) => {
    started = undefined;
    throw error;
  });
  return started;
}

export function App() {
  // Each field on its own, so a change elsewhere in the store, such as a session's, doesn't draw the app again.
  const leftOpen = useApp((s) => panelsOf(s).leftOpen);
  const rightOpen = useApp((s) => panelsOf(s).rightOpen);
  const toggleLeft = useApp((s) => s.toggleLeft);
  const toggleRight = useApp((s) => s.toggleRight);
  const setDialog = useApp((s) => s.setDialog);
  const hasConnections = useApp((s) => s.connections.length > 0);
  const activeId = useApp((s) => s.activeId);
  const dialog = useApp((s) => s.dialog);
  const error = useApp((s) => s.error);
  const setError = useApp((s) => s.setError);
  const { current } = useFeatures();
  const linked = useApp((s) => s.link.state === "connected" || s.link.state === "reconnecting");
  // A feature without a panel leaves its toggle disabled.
  const hasLeft = linked && current.left;
  const hasRight = linked && current.right;
  const showLeft = hasLeft && leftOpen;
  const showRight = hasRight && rightOpen;
  const leftWidth = useApp((s) => widthsOf(s).leftWidth) ?? DEFAULT_LEFT;
  const rightWidth = useApp((s) => widthsOf(s).rightWidth) ?? DEFAULT_RIGHT;
  const setPanelWidth = useApp((s) => s.setPanelWidth);
  const windowWidth = useWindowWidth();
  const appRef = useRef<HTMLDivElement>(null);
  const docked = windowWidth >= OVERLAYS;
  const { margin, gap } = usePanelChrome();
  const chrome = 2 * margin + (showLeft ? gap : 0) + (showRight ? gap : 0);
  const fit = fitSides(windowWidth, showLeft ? leftWidth : null, showRight ? rightWidth : null, chrome);

  useEffect(() => {
    void initOnce();
  }, []);

  useEffect(() => {
    // Capture, so the layout's keys come before the terminal and anything else on the page.
    window.addEventListener("keydown", runLayoutKey, true);
    return () => window.removeEventListener("keydown", runLayoutKey, true);
  }, []);

  if (!activeId || !hasConnections) return null;
  const plugin = pluginOf(current.id);
  const bounds = () => appRef.current?.getBoundingClientRect() ?? new DOMRect(0, 0, windowWidth, 0);
  // Each side may grow only as far as leaves the middle panel its room beside the other side as drawn.
  const leftMax = Math.max(MIN_SIDE, Math.min(MAX_SIDE, windowWidth - chrome - MIN_MIDDLE - fit.right));
  const rightMax = Math.max(MIN_SIDE, Math.min(MAX_SIDE, windowWidth - chrome - MIN_MIDDLE - fit.left));
  const sizes = { "--left": `${fit.left}px`, "--right": `${fit.right}px` } as CSSProperties;

  return (
    <div ref={appRef} className="app" data-left={showLeft} data-right={showRight} data-feature={current.id} style={docked ? sizes : undefined}>
      <div className="theme-glass" aria-hidden="true"><div data-cell="header" /><div data-cell="left" /><div data-cell="right" /></div>
      <header className="header">
        {/* Always in their places: a part this feature lacks, or no connection, leaves its toggle disabled. */}
        <button type="button" className="icon header-left" aria-label="Toggle left panel" aria-pressed={showLeft} disabled={!hasLeft} title={hasLeft ? "Toggle left panel (Ctrl+Shift+1)" : "No left panel here"} onClick={toggleLeft}>
          <ToolbarIcon side="left" filled={showLeft} />
        </button>
        <div className="header-title">
          <RegionBoundary name="Services" className="failure-inline"><ServiceSwitcher /></RegionBoundary>
          {linked && <RegionBoundary name="Features" className="failure-inline"><FeatureNav /></RegionBoundary>}
          <RegionBoundary name="Update notice" className="failure-inline"><AppOutdated /><UpdateBadge /></RegionBoundary>
        </div>
        <div className="header-tools" role="group" aria-label="Settings and layout">
          <button type="button" className="icon" aria-label="Settings" title="Settings (Ctrl+Shift+7)" onClick={() => setDialog("settings")}>
            <GearIcon />
          </button>
          <AreaToggle area="left" docked={docked} linked={linked} />
          <AreaToggle area="right" docked={docked} linked={linked} />
          <button type="button" className="icon" aria-label="Toggle right panel" aria-pressed={showRight} disabled={!hasRight} title={hasRight ? "Toggle right panel (Ctrl+Shift+0)" : "No right panel here"} onClick={toggleRight}>
            <ToolbarIcon side="right" filled={showRight} />
          </button>
        </div>
      </header>
      {showLeft && (
        <aside className="sidebar" aria-label="Left panel" tabIndex={-1}>
          <RegionBoundary name="The left panel" resetKeys={[current.id]}>
            {current.id === "sessions" ? <Sidebar /> : plugin && <div className="sidebar-scroll"><PluginPanel pluginId={plugin} side="left" /></div>}
          </RegionBoundary>
        </aside>
      )}
      {docked && showLeft && (
        <Splitter
          label="Resize the left panel"
          className="splitter-left"
          value={fit.left}
          min={MIN_SIDE}
          max={leftMax}
          onMove={(x) => setPanelWidth("left", Math.min(leftMax, x - bounds().left - margin - gap / 2))}
          onNudge={(dx) => setPanelWidth("left", Math.min(leftMax, fit.left + dx))}
          onReset={() => setPanelWidth("left", Math.min(leftMax, DEFAULT_LEFT))}
        />
      )}
      <MainArea />
      {docked && showRight && (
        <Splitter
          label="Resize the right panel"
          className="splitter-right"
          value={fit.right}
          min={MIN_SIDE}
          max={rightMax}
          onMove={(x) => setPanelWidth("right", Math.min(rightMax, bounds().right - x - margin - gap / 2))}
          onNudge={(dx) => setPanelWidth("right", Math.min(rightMax, fit.right - dx))}
          onReset={() => setPanelWidth("right", Math.min(rightMax, DEFAULT_RIGHT))}
        />
      )}
      {showRight && (
        <aside className="details" aria-label="Right panel" tabIndex={-1}>
          <RegionBoundary name="The right panel" resetKeys={[current.id]}>
            {current.id === "sessions" ? <DetailsPanel /> : plugin && <PluginPanel pluginId={plugin} side="right" />}
          </RegionBoundary>
        </aside>
      )}
      {(showLeft || showRight) && <div className="scrim" onClick={() => { if (showLeft) toggleLeft(); if (showRight) toggleRight(); }} />}
      {dialog === "add-service" && <RegionBoundary overlay name="This dialog" onDismiss={() => setDialog(null)}><AddServiceDialog /></RegionBoundary>}
      {dialog === "settings" && <RegionBoundary overlay name="Settings" onDismiss={() => setDialog(null)}><SettingsDialog /></RegionBoundary>}
      {error && (
        <div className="toast" role="alert">
          {error}
          <button type="button" onClick={() => setError(null)} aria-label="Dismiss">
            Dismiss
          </button>
        </div>
      )}
    </div>
  );
}
