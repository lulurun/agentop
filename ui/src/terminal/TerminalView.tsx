import { connectTerminal, terminalGuard, type TerminalLease } from "./transport";
import { ClipboardAddon } from "@xterm/addon-clipboard";
import { FitAddon } from "@xterm/addon-fit";
import { SearchAddon } from "@xterm/addon-search";
import { Unicode11Addon } from "@xterm/addon-unicode11";
import { WebLinksAddon } from "@xterm/addon-web-links";
import { WebglAddon } from "@xterm/addon-webgl";
import { Terminal, type ITheme } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { useEffect, useLayoutEffect, useRef, useState, type MutableRefObject, type ReactNode } from "react";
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

function loadRenderer(term: Terminal) {
  const setting = loadSettings().renderer;
  if (setting === "dom") return;
  try {
    const webgl = new WebglAddon();
    webgl.onContextLoss(() => webgl.dispose()); // falls back to the DOM renderer
    term.loadAddon(webgl);
  } catch {
    // No WebGL here. The DOM renderer takes over.
  }
}

/** Whether tapping the terminal raises a phone's keyboard: not while it isn't typed into. */
function keyboardFor(terminal: Terminal, typing: boolean) {
  const textarea = terminal.textarea;
  if (!textarea) return;
  textarea.readOnly = !typing;
  if (typing) textarea.removeAttribute("inputmode");
  else textarea.setAttribute("inputmode", "none");
}

interface Props {
  client: ServiceClient;
  sessionId: string;
  focusRequest: number;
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

/** The only code that touches xterm, so the terminal library can be replaced in one place. */
export function TerminalView({ client, sessionId, focusRequest, locked = false, overlay, searchable = true, readOnly = false, typing = true, keyboard, onWatchedClick, protectedInput = false }: Props) {
  const host = useRef<HTMLDivElement>(null);
  const lockedRef = useRef(locked || readOnly);
  const searchableRef = useRef(searchable);
  searchableRef.current = searchable;
  const typingRef = useRef(typing);
  // Set while drawing, so a lock holds from the first event after it.
  const protectedRef = useRef(protectedInput);
  protectedRef.current = protectedInput;
  const term = useRef<Terminal | null>(null);
  const search = useRef<SearchAddon | null>(null);
  const reattach = useRef<() => void>(() => {});
  const [status, setStatus] = useState<Status>("connecting");
  const paneSearch = usePaneSearch(!locked, () => term.current?.focus());
  const activeSearch = useRef("");
  activeSearch.current = paneSearch.opened ? paneSearch.query : "";
  const [matches, setMatches] = useState({ resultIndex: 0, resultCount: 0 });
  const navigate = (previous: boolean) => {
    if (!paneSearch.query) return;
    if (previous) search.current?.findPrevious(paneSearch.query, searchOptions());
    else search.current?.findNext(paneSearch.query, searchOptions());
  };
  useEffect(() => {
    if (paneSearch.opened && paneSearch.query) search.current?.findNext(paneSearch.query, { ...searchOptions(), incremental: true });
    else { search.current?.clearDecorations(); setMatches({ resultIndex: 0, resultCount: 0 }); }
  }, [paneSearch.query, paneSearch.opened]);

  useEffect(() => {
    let disposed = false;
    let ws: TerminalLease | null = null;
    let retryDelay = RETRY_MS.first;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;

    const token = terminalTokens();
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const cursorBlinks = () => !readOnly && !reducedMotion.matches && document.documentElement.dataset.hookMotion !== "none";
    let terminalTheme = themeFromTokens(token);
    let decorationOptions = searchOptions();
    const terminal = new Terminal({
      fontFamily: currentTheme() ? token("code") : defaultTheme.shared["code-stack"],
      fontSize: loadSettings().fontSize,
      lineHeight: 1.2,
      cursorBlink: cursorBlinks(),
      allowProposedApi: true, // unicode11 needs it
      scrollback: 2000, // history lives in tmux
      theme: terminalTheme,
      // tmux has the mouse, so a plain drag copies in tmux. Shift-drag, or Option-drag on
      // a Mac, selects in the page instead, for Ctrl+Shift+C.
      macOptionClickForcesSelection: true,
    });
    // The WebGL cursor blinks inside xterm, where CSS cannot stop it.
    const updateCursorMotion = () => { terminal.options.cursorBlink = cursorBlinks(); };
    reducedMotion.addEventListener("change", updateCursorMotion);
    const motionObserver = new MutationObserver(updateCursorMotion);
    motionObserver.observe(document.documentElement, { attributeFilter: ["data-hook-motion"] });
    term.current = terminal;
    const releaseSelection = terminalGuard(client, sessionId, () => terminal.hasSelection() ? "Terminal selection owns input" : undefined);
    const fit = new FitAddon();
    // A read-only terminal shows the window at the size tmux keeps it (sent in a "size" frame),
    // with its font scaled to fit, instead of fitting its columns to the space.
    let windowSize: { cols: number; rows: number } | null = null;
    const fitWindow = () => {
      const box = host.current;
      if (!windowSize || !box?.offsetWidth) return;
      const fontSize = fittingFontSize(box.clientWidth, box.clientHeight, windowSize.cols, windowSize.rows, loadSettings().fontSize, cellWidthRatio(terminal.options.fontFamily));
      if (terminal.options.fontSize !== fontSize) terminal.options.fontSize = fontSize;
      if (terminal.cols !== windowSize.cols || terminal.rows !== windowSize.rows) terminal.resize(windowSize.cols, windowSize.rows);
    };
    const searchAddon = new SearchAddon();
    search.current = searchAddon;
    const results = searchAddon.onDidChangeResults(setMatches);
    terminal.loadAddon(fit);
    terminal.loadAddon(searchAddon);
    terminal.loadAddon(new Unicode11Addon());
    terminal.unicode.activeVersion = "11";
    terminal.loadAddon(new ClipboardAddon(undefined, terminalClipboard(platform.copyText)));
    terminal.loadAddon(new WebLinksAddon((_event, uri) => window.open(uri, "_blank", "noopener")));
    terminal.open(host.current!);
    loadRenderer(terminal);
    if (!readOnly) fit.fit();
    terminal.options.disableStdin = lockedRef.current;
    keyboardFor(terminal, typingRef.current);
    if (!lockedRef.current && typingRef.current && searchableRef.current) terminal.focus();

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

    const send = (data: string | Uint8Array<ArrayBuffer>) => {
      if (lockedRef.current) return;
      const text = typeof data === "string" ? data : String.fromCharCode(...data);
      if (protectedRef.current ? !isWheelReport(text) : !typingRef.current && !isMouseReport(text)) return;
      if (ws?.readyState === WebSocket.OPEN) ws.send(typeof data === "string" ? new TextEncoder().encode(data) : data);
    };
    if (keyboard) {
      keyboard.current = (data) => {
        if (lockedRef.current || protectedRef.current || readOnly || ws?.readyState !== WebSocket.OPEN) return false;
        return ws.send(new TextEncoder().encode(data));
      };
    }
    let held = false;
    let lastSent: { cols: number; rows: number } | undefined;
    function sendSize() {
      const { cols, rows } = terminal;
      if (held || readOnly || ws?.readyState !== WebSocket.OPEN ||
          (lastSent?.cols === cols && lastSent.rows === rows)) return;
      if (ws.send(JSON.stringify({ type: "resize", cols, rows }))) lastSent = { cols, rows };
    }

    const inputs = [
      terminal.onData(send),
      terminal.onBinary((data) => send(Uint8Array.from(data, (c) => c.charCodeAt(0)))),
      terminal.onResize(sendSize),
    ];

    function scheduleRetry() {
      if (disposed) return;
      setStatus("reconnecting");
      retryTimer = setTimeout(() => void attach(), retryDelay);
      retryDelay = Math.min(retryDelay * 2, RETRY_MS.max);
    }

    async function attach() {
      if (disposed) return;
      let socket: TerminalLease;
      try {
        const connection = await connectTerminal(client, sessionId, terminal.cols, terminal.rows, readOnly);
        if (disposed) { if (!connection.listeners.size) connection.dispose(); return; }
        socket = connection.attach();
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) return;
        scheduleRetry();
        return;
      }
      ws = socket;
      let closing: Status | null = null;

      socket.onopen = () => {
        retryDelay = RETRY_MS.first;
        terminal.reset(); // tmux repaints the whole screen on attach
        lastSent = undefined;
        if (ws === socket) sendSize();
        setStatus("live");
      };
      socket.onmessage = (message) => {
        if (typeof message.data === "string") {
          const control = JSON.parse(message.data);
          if (control.type === "closed") closing = control.reason === "detached" ? "detached" : "ended";
          if (control.type === "size" && readOnly) {
            windowSize = { cols: control.cols, rows: control.rows };
            fitWindow();
          }
        } else {
          terminal.write(new Uint8Array(message.data));
        }
      };
      socket.onclose = (event) => {
        if (disposed) return;
        if (closing) setStatus(closing);
        else if (event.code === WS_NO_SESSION) setStatus("ended");
        else scheduleRetry(); // includes WS_INVALID_TICKET: the next try gets a new ticket
      };
    }

    reattach.current = () => {
      setStatus("connecting");
      void attach();
    };

    let remeasureWhenShown = false;
    function fitBox() {
      const box = host.current;
      if (disposed || !box?.offsetWidth || !box.offsetHeight) return;
      if (remeasureWhenShown) {
        remeasureWhenShown = false;
        const family = terminal.options.fontFamily;
        // A DOM-based xterm metric probe can keep the old size until the host has a box.
        terminal.options.fontFamily = `${family}, monospace`;
        terminal.options.fontFamily = family;
        terminal.clearTextureAtlas();
      }
      if (readOnly) fitWindow();
      else fit.fit();
    }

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
      update(geometryChanged) {
        const token = terminalTokens();
        const fontFamily = token("code");
        if (geometryChanged) measuredFonts.delete(fontFamily);
        if (terminal.options.fontFamily !== fontFamily) {
          remeasureWhenShown = !host.current?.offsetWidth || !host.current.offsetHeight;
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
        if ((colorsChanged || searchChanged) && activeSearch.current) {
          searchAddon.clearDecorations();
          searchAddon.findNext(activeSearch.current, { ...options, incremental: true });
        }
      },
      fit: fitBox,
      release() {
        held = false;
        sendSize();
      },
    });
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(fitFrame);
      fitFrame = requestAnimationFrame(() => {
        if (!held) fitBox();
      });
    });
    observer.observe(host.current!);
    const stopTouchScroll = touchScroll(host.current!);

    void Promise.all([document.fonts.ready, themeRuntime.fontsReady()]).then(() => {
      if (disposed) return;
      fitBox();
      void attach();
    });

    return () => {
      disposed = true;
      releaseSelection();
      if (keyboard) keyboard.current = null;
      clearTimeout(retryTimer);
      cancelAnimationFrame(fitFrame);
      observer.disconnect();
      unwatch();
      motionObserver.disconnect();
      reducedMotion.removeEventListener("change", updateCursorMotion);
      stopTouchScroll();
      inputs.forEach((input) => input.dispose());
      ws?.close();
      results.dispose();
      search.current = null;
      terminal.dispose();
      term.current = null;
    };
  }, [client, sessionId, readOnly]);

  useLayoutEffect(() => {
    if (focusRequest && !lockedRef.current) term.current?.focus();
  }, [focusRequest]);

  useEffect(() => {
    lockedRef.current = locked || readOnly;
    const terminal = term.current;
    if (!terminal) return;
    terminal.options.disableStdin = locked || readOnly;
    if (locked) {
      terminal.blur();
    }
  }, [locked, readOnly]);

  useEffect(() => {
    typingRef.current = typing;
    const terminal = term.current;
    if (!terminal) return;
    keyboardFor(terminal, typing);
    if (!typing) terminal.blur();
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
          if (typing || locked || pointer === "touch" || term.current?.hasSelection()) return;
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
          <button type="button" onClick={() => reattach.current()}>
            Attach again
          </button>
        </div>
      )}
      {status === "ended" && !locked && <div className="terminal-note">This tmux session has ended.</div>}
    </div>
  );
}
