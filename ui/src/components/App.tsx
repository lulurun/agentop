import { useEffect, useRef, useSyncExternalStore, type CSSProperties } from "react";
import { PluginPanel } from "../plugins/Slot";
import { areasKey, areaToggle, OVERLAYS, parseAreas, runAreaToggle, runLayoutKey } from "../layoutActions";
import { closePalette, usePalette } from "../palette/open";
import { Palette, PaletteButton } from "../palette/Palette";
import { panelsOf, useApp, widthsOf } from "../store";
import type { Area } from "../tabs";
import { DEFAULT_LEFT, DEFAULT_RIGHT, fitSides, MAX_SIDE, MIN_MIDDLE, MIN_SIDE } from "../sizes";
import { RegionBoundary } from "./ErrorBoundary";
import { Splitter } from "./Splitter";
import { watchThemeCommit } from "../theme/apply";
import { pluginOf } from "../features";
import { DetailsPanel } from "./DetailsPanel";
import { AddServiceDialog } from "./ServiceDialogs";
import { AppOutdated, ServiceSwitcher, UpdateBadge } from "./ServiceSwitcher";
import { MainArea } from "./MainArea";
import { SettingsDialog } from "./SettingsDialog";
import { LayoutsDialog, RestoredNotice } from "../snapshots/LayoutsDialog";
import { Sidebar } from "./Sidebar";
import { GearIcon, ToolbarIcon } from "./icons";
import { useFeatures, FeatureNav } from "./FeatureNav";

const onResize = (notify: () => void) => {
  window.addEventListener("resize", notify);
  return () => window.removeEventListener("resize", notify);
};

/** The window's width, drawn again as it changes. */
export function useWindowWidth(): number {
  return useSyncExternalStore(onResize, () => window.innerWidth);
}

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
  const palette = usePalette((s) => s.open);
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
        <PaletteButton />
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
      {dialog === "layouts" && <RegionBoundary overlay name="Saved layouts" onDismiss={() => setDialog(null)}><LayoutsDialog /></RegionBoundary>}
      {palette && <RegionBoundary overlay name="The command palette" onDismiss={() => closePalette()}><Palette /></RegionBoundary>}
      {error && (
        <div className="toast" role="alert">
          {error}
          <button type="button" onClick={() => setError(null)} aria-label="Dismiss">
            Dismiss
          </button>
        </div>
      )}
      <RegionBoundary name="The restored layout's notice" className="failure-inline"><RestoredNotice /></RegionBoundary>
    </div>
  );
}
