/** Opening and closing the command palette: which keys it keeps to itself, and where the focus goes back to. */
import { flushSync } from "react-dom";
import { create } from "zustand";

export const usePalette = create<{ open: boolean }>(() => ({ open: false }));

/** Physical keys now down, and those of them pressed for the palette: these stay its own until they are let go. */
const down = new Set<string>();
const held = new Set<string>();
let guarding = false;
let dialogs = 0;

export const keyIsHeld = (code: string) => held.has(code);

function onKeyDown(event: KeyboardEvent) {
  if (held.has(event.code)) {
    event.preventDefault();
    event.stopImmediatePropagation();
  } else if (event.code) down.add(event.code);
}

function onKeyUp(event: KeyboardEvent) {
  down.delete(event.code);
  held.delete(event.code);
  relax();
}

function onBlur() {
  down.clear();
  held.clear();
  relax();
}

function guard() {
  if (guarding) return;
  guarding = true;
  window.addEventListener("keydown", onKeyDown, true);
  window.addEventListener("keyup", onKeyUp, true);
  window.addEventListener("blur", onBlur);
}

function relax() {
  if (!guarding || held.size || dialogs || usePalette.getState().open) return;
  guarding = false;
  down.clear();
  window.removeEventListener("keydown", onKeyDown, true);
  window.removeEventListener("keyup", onKeyUp, true);
  window.removeEventListener("blur", onBlur);
}

/** For a dialog that leads to a terminal: a key still down as it closes types nowhere until it is let go. Returns its end. */
export function guardKeys(): () => void {
  dialogs++;
  guard();
  return () => {
    dialogs--;
    for (const code of down) held.add(code);
    relax();
  };
}

/** What had the keyboard, and what was selected there. */
interface Focus {
  element: HTMLElement | null;
  text: [number, number, "forward" | "backward" | "none" | null] | null;
  ranges: Range[];
}

let before: Focus | null = null;

const isTextBox = (element: Element | null): element is HTMLInputElement | HTMLTextAreaElement =>
  element instanceof HTMLTextAreaElement || element instanceof HTMLInputElement;

function readFocus(): Focus {
  const element = document.activeElement instanceof HTMLElement && document.activeElement !== document.body ? document.activeElement : null;
  const selection = document.getSelection();
  const ranges = selection && !isTextBox(element) ? Array.from({ length: selection.rangeCount }, (_, i) => selection.getRangeAt(i).cloneRange()) : [];
  // An input of a type without a caret has null here.
  const text = isTextBox(element) && element.selectionStart !== null ? [element.selectionStart, element.selectionEnd!, element.selectionDirection] as Focus["text"] : null;
  return { element, text, ranges };
}

/** Put the keyboard and the selection back. False when what had them has gone. */
function restoreFocus({ element, text, ranges }: Focus): boolean {
  if (element && !element.isConnected) return false;
  if (element) {
    element.focus({ preventScroll: true });
    if (text && isTextBox(element)) element.setSelectionRange(text[0], text[1], text[2] ?? undefined);
  }
  const live = ranges.filter((range) => range.startContainer.isConnected);
  if (live.length) {
    const selection = document.getSelection();
    selection?.removeAllRanges();
    live.forEach((range) => selection?.addRange(range));
  }
  return true;
}

/** Opened in the same event, so the next key is already the palette's. Not over a dialog, whose keyboard and form it would take. */
export function openPalette(code?: string) {
  if (usePalette.getState().open || document.querySelector("dialog[open]")) return;
  before = readFocus();
  if (code) held.add(code);
  guard();
  flushSync(() => usePalette.setState({ open: true }));
}

/**
 * Close it and give the keyboard back, or with `leave`, to nobody: what is gone to next takes it, and a key
 * pressed meanwhile must not reach the terminal that is being left. A key still down types nowhere until let go.
 */
export function closePalette({ leave = false }: { leave?: boolean } = {}): boolean {
  if (!usePalette.getState().open) return true;
  for (const code of down) held.add(code);
  flushSync(() => usePalette.setState({ open: false }));
  relax();
  const focus = before;
  before = null;
  return leave || !focus || restoreFocus(focus);
}

export function togglePalette(code?: string) {
  if (usePalette.getState().open) closePalette();
  else openPalette(code);
}
