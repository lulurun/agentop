import { holdBack } from "./settled";
import { displayTerminal, terminalGuard, type TerminalLease } from "./transport";
import { register, takeParked, TerminalTab, hold, unregister, type PooledTerminal } from "./pool";
import { AreaHidden } from "./areaHidden";
import { ClipboardAddon } from "@xterm/addon-clipboard";
import { FitAddon } from "@xterm/addon-fit";
import { SearchAddon } from "@xterm/addon-search";
import { Unicode11Addon } from "@xterm/addon-unicode11";
import { WebLinksAddon } from "@xterm/addon-web-links";
import { WebglAddon } from "@xterm/addon-webgl";
import { Terminal, type ITheme } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { useContext, useEffect, useLayoutEffect, useRef, useState, type MutableRefObject, type ReactNode } from "react";
import { ApiError, type ServiceClient } from "../api/client";
import { layoutAction } from "../hotkeys";
import { SearchBar, usePaneSearch } from "../search/PaneSearch";
import { platform } from "../platform";
import { loadSettings } from "../settings";
import { currentTheme, watchTerminal } from "../theme/apply";
import { defaultTheme } from "../theme/default";
import { themeRuntime } from "../theme/runtime";
import { terminalClipboard } from "./clipboard";
import { isMouseReport, isWheelReport } from "./mouse";
import { touchScroll } from "./touchScroll";

type Status = "connecting" | "live" | "reconnecting" | "detached" | "ended";

const RETRY_MS = { first: 500, max: 10_000 };
const WS_NO_SESSION = 4404;
/** A font request can hang: past this the terminal opens with the fallback, and is fitted again if the font comes. */
const FONT_WAIT_MS = 3_000;

function terminalTokens() {
  const style = getComputedStyle(document.documentElement);
  return (name: string) => style.getPropertyValue(`--${name}`).trim();
}

const ansiColors = [
  "black", "red", "green", "yellow", "blue", "magenta", "cyan", "white",
  "brightBlack", "brightRed", "brightGreen", "brightYellow", "brightBlue", "brightMagenta", "brightCyan", "brightWhite",
] as const;

function themeFromTokens(token: ReturnType<typeof terminalTokens>): ITheme {
  const theme: ITheme = {
    background: token("term-bg"),
    foreground: token("term-fg"),
    cursor: token("term-cursor"),
    selectionBackground: token("term-selection"),
  };
  ansiColors.forEach((key, index) => {
    const color = token(`ansi-${index}`);
    if (color) theme[key] = color;
  });
  return theme;
}

function searchOptions() {
  const token = terminalTokens();
  return {
    regex: false,
    caseSensitive: false,
    decorations: {
      matchBackground: token("search-match"),
      matchOverviewRuler: token("search-match-ruler"),
      activeMatchBackground: token("search-active"),
      activeMatchColorOverviewRuler: token("search-active-ruler"),
    },
  };
}

const measuredFonts = new Map<string, number>();

/** A cell's width per pixel of font size, measured once per active font. */
function cellWidthRatio(family = terminalTokens()("code")): number {
  const cached = measuredFonts.get(family);
  if (cached !== undefined) return cached;
  let ratio = 0.6;
  try {
    const context = document.createElement("canvas").getContext("2d");
    if (context && family) {
      context.font = `100px ${family}`;
      ratio = context.measureText("M").width / 100 || ratio;
    }
  } catch {
    // No canvas: use the usual ratio of a monospace font.
  }
  measuredFonts.set(family, ratio);
  return ratio;
}

/** The font size that shows a window of `cols` × `rows` whole in `host`, no larger than `max`. */
export function fittingFontSize(width: number, height: number, cols: number, rows: number, max: number, ratio = cellWidthRatio()): number {
  const size = Math.min(width / (cols * ratio), height / (rows * 1.2), max);
  return Math.max(6, Math.floor(size * 2) / 2);
}

function loadRenderer(term: Terminal): WebglAddon | null {
  if (loadSettings().renderer === "dom") return null;
  try {
    const webgl = new WebglAddon();
    webgl.onContextLoss(() => webgl.dispose()); // falls back to the DOM renderer
    term.loadAddon(webgl);
    return webgl;
  } catch {
    return null; // No WebGL here. The DOM renderer takes over.
  }
}

/** Disposing the addon leaves its context alive until garbage collection, and past about 16 the browser drops the oldest. */
function releaseRenderer(webgl: WebglAddon, root: HTMLElement) {
  const canvases = [...root.querySelectorAll("canvas")];
  webgl.dispose();
  for (const canvas of canvases) {
    if (!canvas.isConnected) canvas.getContext("webgl2")?.getExtension("WEBGL_lose_context")?.loseContext();
  }
}

/** Whether tapping the terminal raises a phone's keyboard: not while it isn't typed into. */
function keyboardFor(terminal: Terminal, typing: boolean) {
  const textarea = terminal.textarea;
  if (!textarea) return;
  // xterm sets readOnly from disableStdin alone, and only when that changes: call this after changing it.
  textarea.readOnly = !typing || !!terminal.options.disableStdin;
  if (typing) textarea.removeAttribute("inputmode");
  else textarea.setAttribute("inputmode", "none");
}

interface Props {
  client: ServiceClient;
  sessionId: string;
  focusRequest: number;
  /** False while kept out of sight: the terminal is then the pool's, and no part of it is on the page. */
  visible?: boolean;
  /** Shown but not typed into: input is dropped and the overlay covers the screen. */
  locked?: boolean;
  overlay?: ReactNode;
  /** Whether the terminal takes the keyboard when it opens. Off for a terminal in an area that isn't active. */
  searchable?: boolean;
  /** Watched only: nothing typed is sent, it never takes the keyboard, and tmux keeps the window's size. Fixed for the terminal's life. */
  readOnly?: boolean;
  /**
   * False while something else takes the input, such as an input bar below:
   * keys are dropped and a tap doesn't raise a phone's keyboard, but the terminal
   * still takes the tab's size and scrolls tmux. It can change at any time.
   */
  typing?: boolean;
  /**
   * Set to a function that types into the terminal as its keyboard would, through
   * tmux's client, so tmux's own keys (its prefix) work. It types even while
   * `typing` is off, and returns false when the terminal isn't connected.
   */
  keyboard?: MutableRefObject<((data: string) => boolean) | null>;
  /** A mouse click on the terminal while `typing` is off, so the input below can take the keyboard. */
  onWatchedClick?: () => void;
  /** Its owner has locked human input: on top of `typing` off, only wheel scrolling reaches tmux, and the keyboard types nothing. */
  protectedInput?: boolean;
}

/** What the view showing a terminal gives it. */
interface Screen {
  setStatus(status: Status): void;
  setMatches(matches: Matches): void;
  /** The text being searched for, or "" with the search form shut. */
  searching(): string;
  keyboard?: MutableRefObject<((data: string) => boolean) | null>;
}

type Matches = { resultIndex: number; resultCount: number };

/** One xterm and its lease, which outlive the view that shows them (pool.ts). */
class Instance implements PooledTerminal {
  readonly tags = new Set<string>();
  readonly terminal: Terminal;
  readonly search = new SearchAddon();
  status: Status = "connecting";
  locked: boolean;
  typing = true;
  protectedInput = false;
  private readonly root = document.createElement("div");
  private readonly fit = new FitAddon();
  private screen: Screen | null = null;
  private lease: TerminalLease | null = null;
  private webgl: WebglAddon | null = null;
  private opened = false;
  private connecting = false;
  private releaseSelection = () => {};
  private doomed = false;
  private disposed = false;
  private retryDelay = RETRY_MS.first;
  private retryTimer: ReturnType<typeof setTimeout> | undefined;
  private lastSent: { cols: number; rows: number } | undefined;
  /** Copies (OSC 52) reach the clipboard: only once what was sent while hidden has been parsed. */
  private copies = false;
  private watches = 0;
  /** The next fit must measure a cell again: the one xterm has is of another font, or of no box. */
  private stale = false;
  private fitBox = () => {};
  private sendSize = () => {};
  private cleanup: (() => void)[] = [];

  constructor(readonly client: ServiceClient, readonly session: string, readonly readOnly: boolean, readonly variant: string) {
    this.locked = readOnly;
    this.root.className = "terminal-root";
    const token = terminalTokens();
    this.terminal = new Terminal({
      fontFamily: currentTheme() ? token("code") : defaultTheme.shared["code-stack"],
      fontSize: loadSettings().fontSize,
      lineHeight: 1.2,
      allowProposedApi: true, // unicode11 needs it
      scrollback: 2000, // history lives in tmux
      theme: themeFromTokens(token),
      // tmux has the mouse, so a plain drag copies in tmux. Shift-drag, or Option-drag on
      // a Mac, selects in the page instead, for Ctrl+Shift+C.
      macOptionClickForcesSelection: true,
    });
  }

  get bound() {
    return !!this.screen;
  }

  evictable() {
    return !this.screen && (this.lease?.connection.idle ?? true);
  }

  evict() {
    this.destroy();
  }

  forget() {
    if (this.screen) this.doomed = true;
    else this.destroy();
  }

  tag(tag: string | undefined) {
    if (!tag) return;
    this.tags.add(tag);
    this.doomed = false;
  }

  private setStatus(status: Status) {
    this.status = status;
    this.screen?.setStatus(status);
  }

  show(host: HTMLElement, screen: Screen) {
    this.screen = screen;
    this.watch(true);
    host.appendChild(this.root);
    const first = !this.opened;
    if (first) this.open();
    this.webgl = loadRenderer(this.terminal);
    // Only a selection someone can see owns input.
    this.releaseSelection = terminalGuard(this.client, this.session, () => this.terminal.hasSelection() ? "Terminal selection owns input" : undefined);
    screen.setStatus(this.status);
    if (screen.keyboard) {
      screen.keyboard.current = (data) => {
        if (this.locked || this.protectedInput || this.readOnly || this.lease?.readyState !== WebSocket.OPEN) return false;
        return this.lease.send(new TextEncoder().encode(data));
      };
    }
    if (first) {
      if (!this.readOnly) this.fit.fit();
    } else {
      this.fitBox();
      this.terminal.refresh(0, this.terminal.rows - 1);
    }
    this.terminal.options.disableStdin = this.locked;
    keyboardFor(this.terminal, this.typing);
    hold(this);
    if (first) this.start();
  }

  /** Make tmux size the window for this client again, as attaching would. */
  reclaimSize() {
    this.lastSent = undefined;
    this.sendSize();
  }

  /** The view is gone or out of sight: keep what can be shown again as it is. */
  park() {
    const screen = this.screen;
    if (!screen || this.disposed) return;
    if (screen.keyboard) screen.keyboard.current = null;
    this.releaseSelection();
    this.watch(false);
    // The addon would otherwise keep highlighting what a hidden terminal receives.
    this.search.clearDecorations();
    this.screen = null;
    if (this.webgl) releaseRenderer(this.webgl, this.root);
    this.webgl = null;
    this.root.remove();
    // Nothing hidden retries: the next view attaches anew.
    if (this.doomed || !this.connecting || this.status === "reconnecting") this.destroy();
    else hold(this);
  }

  destroy() {
    if (this.disposed) return;
    this.disposed = true;
    this.watches++;
    unregister(this);
    clearTimeout(this.retryTimer);
    this.releaseSelection();
    this.cleanup.forEach((clean) => clean());
    if (this.screen?.keyboard) this.screen.keyboard.current = null;
    this.screen = null;
    const connection = this.lease?.connection;
    this.lease?.close();
    // Also one kept after SDK input: nothing of a session left behind stays open.
    if (connection && !connection.listeners.size && connection.idle) connection.dispose();
    this.lease = null;
    if (this.webgl) releaseRenderer(this.webgl, this.root);
    this.webgl = null;
    this.terminal.dispose();
    this.root.remove();
  }

  /** Tell the socket whether this is on screen; copies wait for its output to be live. */
  private watch(on: boolean) {
    this.blockCopies();
    if (!this.lease) return;
    this.lease.watch(on);
    if (on && this.lease.connection.live) this.allowCopies();
  }

  private blockCopies() {
    this.watches++;
    this.copies = false;
  }

  private allowCopies() {
    const watch = ++this.watches;
    if (this.disposed) return;
    // Bytes handed to xterm before now may still be waiting to be parsed.
    this.terminal.write(new Uint8Array(0), () => { if (watch === this.watches && this.screen) this.copies = true; });
  }

  reattach() {
    this.setStatus("connecting");
    void this.attach();
  }

  private send = (data: string | Uint8Array<ArrayBuffer>) => {
    if (this.locked) return;
    const text = typeof data === "string" ? data : String.fromCharCode(...data);
    if (this.protectedInput ? !isWheelReport(text) : !this.typing && !isMouseReport(text)) return;
    if (this.lease?.readyState === WebSocket.OPEN) this.lease.send(typeof data === "string" ? new TextEncoder().encode(data) : data);
  };

  private open() {
    this.opened = true;
    const { terminal, root, readOnly } = this;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const cursorBlinks = () => !readOnly && !reducedMotion.matches && document.documentElement.dataset.hookMotion !== "none";
    terminal.options.cursorBlink = cursorBlinks();
    let terminalTheme = terminal.options.theme;
    let decorationOptions = searchOptions();
    // The WebGL cursor blinks inside xterm, where CSS cannot stop it.
    const updateCursorMotion = () => { terminal.options.cursorBlink = cursorBlinks(); };
    reducedMotion.addEventListener("change", updateCursorMotion);
    const motionObserver = new MutationObserver(updateCursorMotion);
    motionObserver.observe(document.documentElement, { attributeFilter: ["data-hook-motion"] });
    // A read-only terminal shows the window at the size tmux keeps it (sent in a "size" frame),
    // with its font scaled to fit, instead of fitting its columns to the space.
    let windowSize: { cols: number; rows: number } | null = null;
    const fitWindow = () => {
      if (!windowSize || !root.offsetWidth) return;
      const fontSize = fittingFontSize(root.clientWidth, root.clientHeight, windowSize.cols, windowSize.rows, loadSettings().fontSize, cellWidthRatio(terminal.options.fontFamily));
      if (terminal.options.fontSize !== fontSize) terminal.options.fontSize = fontSize;
      if (terminal.cols !== windowSize.cols || terminal.rows !== windowSize.rows) terminal.resize(windowSize.cols, windowSize.rows);
    };
    const results = this.search.onDidChangeResults((matches) => this.screen?.setMatches(matches));
    terminal.loadAddon(this.fit);
    terminal.loadAddon(this.search);
    terminal.loadAddon(new Unicode11Addon());
    terminal.unicode.activeVersion = "11";
    // A terminal nobody is looking at must not replace what the user has copied.
    terminal.loadAddon(new ClipboardAddon(undefined, terminalClipboard(async (text) => { if (this.screen && this.copies) await platform.copyText(text); })));
    terminal.loadAddon(new WebLinksAddon((_event, uri) => window.open(uri, "_blank", "noopener")));
    terminal.open(root);

    terminal.attachCustomKeyEventHandler((event) => {
      if (layoutAction(event)) return false;
      const copy = event.type === "keydown" && event.ctrlKey && event.shiftKey && event.code === "KeyC";
      if (copy && terminal.hasSelection()) {
        event.preventDefault();
        void platform.copyText(terminal.getSelection());
        return false;
      }
      return true;
    });

    let held = false;
    this.sendSize = () => {
      const { cols, rows } = terminal;
      if (held || readOnly || !this.screen || this.lease?.readyState !== WebSocket.OPEN ||
          (this.lastSent?.cols === cols && this.lastSent.rows === rows)) return;
      if (this.lease.send(JSON.stringify({ type: "resize", cols, rows }))) this.lastSent = { cols, rows };
    };

    const inputs = [
      terminal.onData(this.send),
      terminal.onBinary((data) => this.send(Uint8Array.from(data, (c) => c.charCodeAt(0)))),
      terminal.onResize(() => this.sendSize()),
    ];

    this.fitBox = () => {
      if (this.disposed || !root.offsetWidth || !root.offsetHeight) return;
      if (this.stale) {
        this.stale = false;
        const family = terminal.options.fontFamily;
        // xterm measures again only when the font option changes.
        terminal.options.fontFamily = `${family}, monospace`;
        terminal.options.fontFamily = family;
        terminal.clearTextureAtlas();
      }
      if (readOnly) fitWindow();
      else this.fit.fit();
    };
    this.onSize = (size) => {
      windowSize = size;
      fitWindow();
    };

    let fitFrame = 0;
    const unwatch = watchTerminal({
      suspend() {
        held = true;
        const { cols, rows } = terminal;
        const fontSize = terminal.options.fontSize;
        return () => {
          if (terminal.options.fontSize !== fontSize) terminal.options.fontSize = fontSize;
          if (terminal.cols !== cols || terminal.rows !== rows) terminal.resize(cols, rows);
        };
      },
      update: (geometryChanged) => {
        const token = terminalTokens();
        const fontFamily = token("code");
        if (geometryChanged) measuredFonts.delete(fontFamily);
        if (terminal.options.fontFamily !== fontFamily) {
          this.stale = !root.offsetWidth || !root.offsetHeight;
          terminal.options.fontFamily = fontFamily;
        }
        const colors = themeFromTokens(token);
        const options = searchOptions();
        const colorsChanged = JSON.stringify(terminalTheme) !== JSON.stringify(colors);
        const searchChanged = JSON.stringify(decorationOptions) !== JSON.stringify(options);
        if (colorsChanged) {
          terminalTheme = colors;
          terminal.options.theme = colors;
        }
        if (geometryChanged || colorsChanged) terminal.clearTextureAtlas();
        updateCursorMotion();
        decorationOptions = options;
        const searching = this.screen?.searching();
        if ((colorsChanged || searchChanged) && searching) {
          this.search.clearDecorations();
          this.search.findNext(searching, { ...options, incremental: true });
        }
      },
      fit: () => this.fitBox(),
      release: () => {
        held = false;
        this.sendSize();
      },
    });
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(fitFrame);
      fitFrame = requestAnimationFrame(() => {
        if (!held) this.fitBox();
      });
    });
    observer.observe(root);
    const stopTouchScroll = touchScroll(root);

    this.cleanup = [
      () => cancelAnimationFrame(fitFrame),
      () => observer.disconnect(),
      unwatch,
      () => motionObserver.disconnect(),
      () => reducedMotion.removeEventListener("change", updateCursorMotion),
      stopTouchScroll,
      () => inputs.forEach((input) => input.dispose()),
      () => results.dispose(),
    ];
  }

  private onSize: (size: { cols: number; rows: number }) => void = () => {};

  private start() {
    // Asked for by name: `fonts.ready` does not wait for a font nothing has used yet, and the fallback's cell is another size.
    const loaded = themeRuntime.fontsReady().then(async () => {
      const { fontFamily, fontSize } = this.terminal.options;
      await Promise.allSettled(["", "bold "].map((weight) => document.fonts.load(`${weight}${fontSize}px ${fontFamily}`)));
      await document.fonts.ready;
    });
    const refit = () => {
      if (this.disposed) return;
      measuredFonts.delete(this.terminal.options.fontFamily!);
      this.stale = true;
      this.fitBox();
    };
    let late = false;
    const timer = setTimeout(() => {
      late = true;
      refit();
      void this.attach();
    }, FONT_WAIT_MS);
    this.cleanup.push(() => clearTimeout(timer));
    void loaded.then(() => {
      clearTimeout(timer);
      refit();
      if (!late) void this.attach();
    });
  }

  /** A retry or failure with no view to watch it drops the terminal instead. */
  private scheduleRetry() {
    if (this.disposed) return;
    if (!this.screen) {
      this.destroy();
      return;
    }
    this.setStatus("reconnecting");
    this.retryTimer = setTimeout(() => void this.attach(), this.retryDelay);
    this.retryDelay = Math.min(this.retryDelay * 2, RETRY_MS.max);
  }

  private async attach() {
    if (this.disposed) return;
    this.connecting = true;
    let socket: TerminalLease;
    try {
      const connection = await displayTerminal(this.client, this.session, this.terminal.cols, this.terminal.rows, this.readOnly);
      if (this.disposed) { connection.release(); return; }
      socket = connection.attach();
      this.lease?.close();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        if (!this.screen) this.destroy();
        return;
      }
      this.scheduleRetry();
      return;
    }
    this.lease = socket;
    socket.onlive = (live) => {
      if (!live) this.blockCopies();
      else if (this.screen && socket.watching) this.allowCopies();
    };
    if (this.screen) this.watch(true);
    let closing: Status | null = null;

    socket.onopen = () => {
      this.retryDelay = RETRY_MS.first;
      this.doomed = false;
      this.terminal.reset(); // tmux repaints the whole screen on attach
      this.lastSent = undefined;
      if (this.lease === socket) this.sendSize();
      this.setStatus("live");
    };
    socket.onmessage = (message) => {
      if (typeof message.data === "string") {
        const control = JSON.parse(message.data);
        if (control.type === "closed") closing = control.reason === "detached" ? "detached" : "ended";
        if (control.type === "size" && this.readOnly) this.onSize({ cols: control.cols, rows: control.rows });
      } else {
        this.terminal.write(new Uint8Array(message.data));
      }
    };
    socket.onclose = (event) => {
      if (this.disposed || this.lease !== socket) return;
      if (closing) this.setStatus(closing);
      else if (event.code === WS_NO_SESSION) this.setStatus("ended");
      else this.scheduleRetry(); // includes WS_INVALID_TICKET: the next try gets a new ticket
    };
  }
}

/** The only code that touches xterm, so the terminal library can be replaced in one place. */
export function TerminalView({ client, sessionId, focusRequest, visible: asked = true, locked = false, overlay, searchable = true, readOnly = false, typing = true, keyboard, onWatchedClick, protectedInput = false }: Props) {
  const host = useRef<HTMLDivElement>(null);
  const instance = useRef<Instance | null>(null);
  const tab = useContext(TerminalTab);
  const areaHidden = useContext(AreaHidden);
  const visible = asked && !areaHidden;
  // Set while drawing, so a lock holds from the first event after it.
  const protectedRef = useRef(protectedInput);
  protectedRef.current = protectedInput;
  if (instance.current) instance.current.protectedInput = protectedInput;
  const [status, setStatus] = useState<Status>("connecting");
  useEffect(() => (status === "connecting" ? holdBack() : undefined), [status]);
  const paneSearch = usePaneSearch(!locked, () => instance.current?.terminal.focus());
  const activeSearch = useRef("");
  activeSearch.current = paneSearch.opened ? paneSearch.query : "";
  const [matches, setMatches] = useState<Matches>({ resultIndex: 0, resultCount: 0 });
  const navigate = (previous: boolean) => {
    if (!paneSearch.query) return;
    if (previous) instance.current?.search.findPrevious(paneSearch.query, searchOptions());
    else instance.current?.search.findNext(paneSearch.query, searchOptions());
  };
  /** A terminal this view has shown before takes the keyboard only by `focusRequest`. */
  const shownBefore = useRef(false);

  useLayoutEffect(() => {
    if (!visible) return;
    const variant = `${loadSettings().renderer}/${loadSettings().fontSize}`;
    let found = takeParked(client, sessionId, readOnly, variant) as Instance | undefined;
    const reused = !!found;
    if (!found) register((found = new Instance(client, sessionId, readOnly, variant)));
    const shown = found;
    instance.current = shown;
    shown.tag(tab);
    shown.locked = locked || readOnly;
    shown.typing = typing;
    shown.protectedInput = protectedRef.current;
    shown.show(host.current!, { setStatus, setMatches, searching: () => activeSearch.current, keyboard });
    if (activeSearch.current) shown.search.findNext(activeSearch.current, { ...searchOptions(), incremental: true });
    else shown.search.clearDecorations();
    if (!shownBefore.current) {
      if (reused) {
        // A new view starts unselected: the redraw asked for below would drop a selection anyway.
        shown.terminal.clearSelection();
        shown.reclaimSize();
      }
      if (!shown.locked && typing && searchable) shown.terminal.focus();
    }
    shownBefore.current = true;
    return () => {
      shown.park();
      instance.current = null;
    };
  }, [client, sessionId, readOnly, visible]);

  useLayoutEffect(() => instance.current?.tag(tab), [tab]);

  useEffect(() => {
    const shown = instance.current;
    if (paneSearch.opened && paneSearch.query) shown?.search.findNext(paneSearch.query, { ...searchOptions(), incremental: true });
    else { shown?.search.clearDecorations(); setMatches({ resultIndex: 0, resultCount: 0 }); }
  }, [paneSearch.query, paneSearch.opened]);

  useLayoutEffect(() => {
    if (focusRequest && instance.current && !instance.current.locked) instance.current.terminal.focus();
  }, [focusRequest]);

  useEffect(() => {
    const shown = instance.current;
    if (!shown) return;
    shown.locked = locked || readOnly;
    shown.terminal.options.disableStdin = locked || readOnly;
    keyboardFor(shown.terminal, typing);
    if (locked) shown.terminal.blur();
  }, [locked, readOnly]);

  useEffect(() => {
    const shown = instance.current;
    if (!shown) return;
    shown.typing = typing;
    keyboardFor(shown.terminal, typing);
    if (!typing) shown.terminal.blur();
  }, [typing]);

  return (
    <div ref={paneSearch.scope} tabIndex={-1} data-search-scope={!locked || undefined} className="terminal" data-status={status} data-locked={locked || undefined} data-readonly={readOnly || undefined} data-typing={typing ? undefined : "off"}>
      <div
        className="terminal-host"
        ref={host}
        data-testid="terminal"
        inert={locked}
        onClick={(event) => {
          // A tap stays put, so it doesn't raise a phone's keyboard; a selection is kept for Ctrl+Shift+C.
          const pointer = (event.nativeEvent as PointerEvent).pointerType;
          if (typing || locked || pointer === "touch" || instance.current?.terminal.hasSelection()) return;
          onWatchedClick?.();
        }}
      />
      {locked && overlay}
      {!locked && <button className="terminal-search-open" type="button" title="Search terminal (Ctrl+Shift+/)" onClick={paneSearch.open}>Search</button>}
      {paneSearch.opened && <SearchBar search={paneSearch} label="Search terminal" count={matches.resultCount} index={matches.resultIndex} navigate={navigate} note={`${matches.resultCount === 1000 ? "Match count is capped at 1000. " : ""}Loaded terminal buffer only; older tmux history is not searched.}`} />}
      {status === "reconnecting" && !locked && <div className="terminal-note">Reconnecting…</div>}
      {status === "detached" && !locked && (
        <div className="terminal-note">
          Detached from tmux. The session is still running.
          <button type="button" onClick={() => instance.current?.reattach()}>
            Attach again
          </button>
        </div>
      )}
      {status === "ended" && !locked && <div className="terminal-note">This tmux session has ended.</div>}
    </div>
  );
}
