import type { Settings } from "../settings";
import { advanceEpoch, epoch, installResetChord, keys, pendingMatches, resetEvent, resetStorage, resolvedScheme, reviewMs, safeMode, type PendingTheme, type Reset } from "./activation";
import { assignAssetAliases, prepareAssets, type ThemeAssets } from "./assets";
import { commitTheme, currentTheme, initializeThemeLayout, type PreparedTheme } from "./apply";
import { contrastReport } from "./contrast";
import { defaultTheme } from "./default";
import { contractVersion, readCache, themeCacheBase, themeKey, type ThemeCache } from "./grammar";
import { parseTheme, type ThemePackage } from "./package";
import { showReview, showThemeNotice } from "./recoveryView";
import { ThemeStorage, type ThemeLocation, type ThemeRecord } from "./storage";
import { schemeQuery, writeAppearance, writeThemeColor } from "./stylesheet";

type Review = {
  location: ThemeLocation;
  pending: PendingTheme;
  epoch: number;
  cache: ThemeCache;
  prior: string | null;
  view?: ReturnType<typeof showReview>;
  timer?: ReturnType<typeof setTimeout>;
  ready: boolean;
  confirming: boolean;
};

const base = themeCacheBase();

function validated(bytes: Uint8Array<ArrayBuffer>): ThemePackage {
  const theme = parseTheme(bytes);
  const { failures } = contrastReport(theme);
  if (failures.length) throw new Error(`Theme contrast failed. ${failures[0]}`);
  return theme;
}

function fromRecord(record: ThemeRecord) {
  const theme = validated(record.bytes);
  if (theme.id !== record.id || theme.rev !== record.rev) throw new Error("Stored theme record does not match its package.");
  return theme;
}

function cacheFor(record: ThemeRecord, theme: ThemePackage): ThemeCache {
  const { id, rev, inst } = record;
  const { shared, dark, light, hooks } = theme;
  const fonts = [...new Set(theme.fonts.map(({ role }) => role))];
  const cache = { v: 1, contract: contractVersion, base, id, rev, inst, shared, dark, light, hooks, fonts };
  return readCache(JSON.stringify(cache), base, themeKey(record));
}

function explanation(error: unknown): string {
  return error instanceof Error ? error.message : "Theme storage is unavailable.";
}

export class ThemeRuntime {
  private appearance: Settings["theme"] = "system";
  private system?: MediaQueryList;
  private review?: Review;
  private bypass = false;
  private started = false;
  private ready: Promise<unknown> = Promise.resolve();
  private listeners = new Set<() => void>();
  private version = 0;

  constructor(private storage = new ThemeStorage()) {}

  subscribe(listener: () => void) {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  }

  /** A string that changes whenever the stored or pending selection may have. */
  snapshot(): string {
    try {
      return `${localStorage.getItem(keys.id) ?? ""}|${localStorage.getItem(keys.pending) ?? ""}|${this.version}`;
    } catch {
      return `unreadable|${this.version}`;
    }
  }

  private touch() {
    this.version++;
    for (const listener of [...this.listeners]) listener();
  }

  private commit(prepared?: PreparedTheme) {
    commitTheme(prepared, this.appearance, this.system?.matches ?? false);
  }

  private applyCurrent() {
    try {
      this.commit(currentTheme());
    } catch (error) {
      this.revert(`Default restored. ${explanation(error)}`);
    }
  }

  start(appearance: Settings["theme"]) {
    if (this.started) return;
    this.started = true;
    this.appearance = appearance;
    this.system = window.matchMedia?.(schemeQuery);
    initializeThemeLayout(appearance, this.system?.matches ?? false);
    this.system?.addEventListener?.("change", () => {
      if (this.appearance === "system") this.applyCurrent();
    });
    this.bypass = window.__themeBoot?.bypass ?? safeMode();
    if (window.__themeBoot) window.__themeBoot.runtimeReady = true;
    if (!window.__themeBoot?.chordInstalled) installResetChord(() => this.revert());
    window.addEventListener(resetEvent, (event) => {
      this.afterReset((event as CustomEvent<Reset>).detail);
    });
    document.addEventListener("visibilitychange", () => this.checkDeadline());
    writeAppearance(appearance);
    writeThemeColor(defaultTheme[resolvedScheme(appearance, this.system?.matches ?? false)].ink);
    try {
      if (localStorage.getItem(keys.pending) !== null) {
        this.revert("Default restored after an unfinished theme review.");
        return;
      }
      const bootReset = window.__themeBoot?.reset;
      if (bootReset) {
        this.afterReset(bootReset, window.__themeBoot?.recoveredPending ? "Default restored after an unfinished theme review." : undefined);
        return;
      }
      const key = this.bypass ? null : localStorage.getItem(keys.id);
      if (window.__themeBoot?.storageFailed) throw new Error("Theme settings could not be read.");
      this.cleanup();
      if (key && key !== "default") this.restore(key);
      else this.commit();
    } catch (error) {
      if (this.bypass) {
        advanceEpoch();
        this.afterReset({ prior: null, failed: true });
      } else this.revert(`Default restored. ${explanation(error)}`);
    }
  }

  changeAppearance(value: Settings["theme"]) {
    if (this.appearance === value) return;
    this.appearance = value;
    this.applyCurrent();
  }

  async fontsReady() {
    let current: Promise<unknown>;
    do {
      current = this.ready;
      await current;
    } while (current !== this.ready);
  }

  private cleanup(prior: string | null = null) {
    void this.storage.cleanup(() => ({
      pending: localStorage.getItem(keys.pending) !== null,
      active: localStorage.getItem(keys.id),
    }), prior).catch((error: unknown) => {
      showThemeNotice(`Theme storage is unavailable. ${explanation(error)}`);
    });
  }

  private closeReview() {
    const review = this.review;
    if (!review) return;
    this.review = undefined;
    clearTimeout(review.timer);
    review.view?.close();
    this.touch();
  }

  private afterReset(result: Reset, notice?: string) {
    const prior = result.prior ?? this.review?.prior ?? null;
    this.closeReview();
    this.ready = Promise.resolve();
    if (!result.failed) this.cleanup(prior);
    try {
      this.commit();
    } catch (error) {
      notice = `Default restored. ${explanation(error)}`;
    }
    if (result.failed) notice = "Default restored for this page. Theme settings could not be reset in storage.";
    if (notice) showThemeNotice(notice);
    this.touch();
  }

  revert(notice?: string) {
    this.afterReset(resetStorage(), notice);
  }

  private checkDeadline() {
    const review = this.review;
    if (review && Date.now() >= review.pending.deadline) this.cancelReview(review);
  }

  private cancelReview(review: Review, notice?: string) {
    if (this.review !== review) return;
    try {
      if (pendingMatches(review.pending, review.epoch, false)) this.revert(notice);
      else {
        this.closeReview();
        this.handleStorage(null);
        if (notice) showThemeNotice("The theme preview could not be saved.");
      }
    } catch {
      advanceEpoch();
      this.afterReset({ prior: null, failed: true });
    }
  }

  async confirm() {
    const review = this.review;
    if (!review?.ready || review.confirming) return;
    review.confirming = true;
    const stillPending = () => pendingMatches(review.pending, review.epoch);
    try {
      if (!stillPending()) { this.cancelReview(review); return; }
      await this.storage.promote(review.location, stillPending);
      if (!stillPending()) { this.cancelReview(review); return; }
      localStorage.setItem(keys.cache, JSON.stringify(review.cache));
      localStorage.setItem(keys.id, themeKey(review.pending));
      localStorage.removeItem(keys.pending);
    } catch (error) {
      this.cancelReview(review, `Default restored. ${explanation(error)}`);
      return;
    }

    this.closeReview();
    try {
      const marked = await this.storage.mark(review.pending);
      if (!marked && epoch() === review.epoch && localStorage.getItem(keys.id) === themeKey(review.pending)) {
        this.revert("Default restored. The confirmed theme is missing.");
      }
    } catch (error) {
      showThemeNotice(`Theme confirmation could not be finalized in storage. ${explanation(error)}`);
    }
    this.cleanup();
    this.touch();
  }

  private allowed(expectedEpoch: number) {
    return epoch() === expectedEpoch && localStorage.getItem(keys.pending) === null;
  }

  private restore(key: string) {
    const expectedEpoch = epoch();
    const canRestore = () => this.allowed(expectedEpoch) && localStorage.getItem(keys.id) === key;
    const restore = async () => {
      try {
        const record = await this.storage.getExact(key);
        if (!canRestore()) return;
        if (!record) throw new Error("The selected theme is missing.");
        const theme = fromRecord(record);
        const cache = cacheFor(record, theme);
        const assets = await prepareAssets(theme, record);
        if (!canRestore()) return;
        const serialized = JSON.stringify(cache);
        if (localStorage.getItem(keys.cache) !== serialized) localStorage.setItem(keys.cache, serialized);
        if (!canRestore()) return;
        this.commit({ cache, assets, effects: theme.effects, canvas: theme.canvas, panels: theme.panels });
        this.assetNotice(assets);
      } catch (error) {
        if (epoch() !== expectedEpoch) return;
        this.revert(`Default restored. ${explanation(error)}`);
      }
    };
    this.ready = restore();
  }

  handleStorage(key: string | null) {
    try {
      this.reconcile(key);
    } finally {
      this.touch();
    }
  }

  private reconcile(key: string | null) {
    if (!this.started || (key !== null && key !== keys.id && key !== keys.pending)) return;
    try {
      if (localStorage.getItem(keys.pending) !== null) return;
      const active = localStorage.getItem(keys.id);
      if (active && active !== "default" && currentTheme() && themeKey(currentTheme()!.cache) === active && !this.review) return;
      if (this.review && active && themeKey(this.review.pending) === active &&
          currentTheme() && themeKey(currentTheme()!.cache) === active) {
        this.closeReview();
        return;
      }
      if (this.bypass && active && active !== "default") return;
      advanceEpoch();
      this.closeReview();
      if (active && active !== "default" && !this.bypass) this.restore(active);
      else {
        this.ready = Promise.resolve();
        this.commit();
      }
    } catch (error) {
      if (this.bypass) {
        advanceEpoch();
        this.afterReset({ prior: null, failed: true });
      } else this.revert(`Default restored. ${explanation(error)}`);
    }
  }

  private assetNotice(assets: ThemeAssets) {
    if (assets.fontFailed && assets.imageFailed) showThemeNotice("The selected assets could not load. Default fonts and backdrop are in use.");
    else if (assets.fontFailed) showThemeNotice("The selected fonts could not load. Default fonts are in use.");
    else if (assets.imageFailed) showThemeNotice("The selected backdrop could not load. The theme uses its solid backdrop color.");
  }

  private async activate(location: ThemeLocation, theme: ThemePackage, expectedEpoch: number, assets?: ThemeAssets) {
    if (!this.allowed(expectedEpoch)) return false;
    const cache = cacheFor(location.record, theme);
    const { id, rev, inst } = location.record;
    const pending = { id, rev, inst, deadline: Date.now() + reviewMs };
    const prior = localStorage.getItem(keys.id);
    if (!this.allowed(expectedEpoch)) return false;
    try {
      localStorage.setItem(keys.pending, JSON.stringify(pending));
    } catch (error) {
      showThemeNotice("The theme preview could not be saved.");
      throw error;
    }
    const review: Review = { location, pending, epoch: expectedEpoch, cache, prior, ready: false, confirming: false };
    this.review = review;
    this.touch();
    const apply = async () => {
      try {
        if (!pendingMatches(pending, expectedEpoch)) throw new Error("The theme review could not be saved.");
        review.timer = setTimeout(() => this.checkDeadline(), Math.max(0, pending.deadline - Date.now()));
        review.view = showReview(() => void this.confirm(), () => this.cancelReview(review));
        const prepared = assets ?? await prepareAssets(theme, location.record);
        if (!pendingMatches(pending, expectedEpoch)) {
          this.cancelReview(review);
          return false;
        }
        this.commit({ cache, assets: prepared, effects: theme.effects, canvas: theme.canvas, panels: theme.panels });
        review.ready = true;
        review.view.ready();
        this.assetNotice(prepared);
        return true;
      } catch (error) {
        this.cancelReview(review, `Default restored. ${explanation(error)}`);
        return false;
      }
    };
    this.ready = apply();
    return this.ready as Promise<boolean>;
  }

  inspect(bytes: Uint8Array<ArrayBuffer>) {
    return validated(bytes);
  }

  list() {
    return this.storage.list();
  }

  async select(key: string) {
    if (key === "default") {
      this.revert();
      return true;
    }
    try {
      if (!this.allowed(epoch())) return false;
      const shown = currentTheme();
      if (shown && themeKey(shown.cache) === key) return true;
      const expectedEpoch = advanceEpoch();
      const record = await this.storage.getExact(key);
      if (!this.allowed(expectedEpoch)) return false;
      if (!record) throw new Error("The selected theme is missing.");
      return await this.activate({ record, candidate: false }, fromRecord(record), expectedEpoch);
    } catch (error) {
      showThemeNotice(explanation(error));
      return false;
    }
  }

  async install(bytes: Uint8Array<ArrayBuffer>, allowReplace = false) {
    if (!this.allowed(epoch())) return "busy";
    const expectedEpoch = advanceEpoch();
    const theme = validated(bytes);
    const current = (await this.storage.list()).find((record) => record.id === theme.id);
    if (!this.allowed(expectedEpoch)) return "busy";
    if (current?.bytes.length === bytes.length && current.bytes.every((byte, index) => byte === bytes[index])) return "unchanged";
    if (current && !allowReplace) return "replace";
    const assets = await prepareAssets(theme);
    if (!this.allowed(expectedEpoch)) return "busy";
    if (assets.fontFailed) throw new Error("The theme fonts could not be imported.");
    const location = await this.storage.install({ id: theme.id, rev: theme.rev, name: theme.name, bytes }, allowReplace, () => this.allowed(expectedEpoch));
    if (!this.allowed(expectedEpoch)) return "busy";
    if (!location) return "replace";
    if (location.unchanged) return "unchanged";
    assignAssetAliases(assets, location.record);
    return await this.activate(location, theme, expectedEpoch, assets) ? "pending" : "busy";
  }

  async remove(id: string) {
    const expectedEpoch = epoch();
    await this.storage.remove(id, () => {
      if (!this.allowed(expectedEpoch) || currentTheme()?.cache.id === id) return false;
      return !localStorage.getItem(keys.id)?.startsWith(`${id}@`);
    });
    this.touch();
  }
}

export const themeRuntime = new ThemeRuntime();
