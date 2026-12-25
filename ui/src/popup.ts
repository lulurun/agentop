/** Behaviour shared by popups: moving through items, typeahead, dismissal and focus return. No styling. */
import { useEffect, useLayoutEffect, useRef, type KeyboardEvent, type RefObject } from "react";

/** The item a navigation key moves to, or null for any other key. `index` is -1 when none is active. */
export function moveIndex(
  key: string,
  index: number,
  count: number,
  { wrap = false, page = 0, enabled = () => true }: { wrap?: boolean; page?: number; enabled?(index: number): boolean } = {},
): number | null {
  const usable = Array.from({ length: count }, (_, i) => i).filter(enabled);
  const paged = page > 0 && (key === "PageUp" || key === "PageDown");
  if (!paged && !["ArrowUp", "ArrowDown", "Home", "End"].includes(key)) return null;
  if (!usable.length) return null;
  if (key === "Home") return usable[0];
  if (key === "End") return usable[usable.length - 1];
  const down = key === "ArrowDown" || key === "PageDown";
  const after = usable.findIndex((i) => (down ? i > index : i >= index));
  const next = down
    ? after < 0 ? usable.length : after
    : index < 0 ? usable.length - 1 : (after < 0 ? usable.length : after) - 1;
  const at = paged ? next + (down ? page - 1 : 1 - page) : next;
  if (wrap && !paged) return usable[(at + usable.length) % usable.length];
  return usable[Math.max(0, Math.min(usable.length - 1, at))];
}

/**
 * Typing finds an item by the start of its label. Keys within `timeout` of each other make a
 * prefix, a repeated letter cycles, and Space only extends a prefix.
 */
export function createTypeahead(timeout = 500) {
  let typed = "";
  let last = -Infinity;
  /** The matching index, -1 for no match, or null for a key that isn't typing. */
  return (key: string, labels: string[], index: number, enabled: (index: number) => boolean = () => true, now = Date.now()) => {
    if (now - last > timeout) typed = "";
    if (key.length !== 1 || (key === " " && !typed)) return null;
    last = now;
    typed += key.toLowerCase();
    const repeated = [...typed].every((c) => c === typed[0]);
    const prefix = repeated ? typed[0] : typed;
    const from = repeated ? index + 1 : Math.max(index, 0);
    for (let step = 0; step < labels.length; step++) {
      const i = (from + step) % labels.length;
      if (enabled(i) && labels[i].trim().toLowerCase().startsWith(prefix)) return i;
    }
    return -1;
  };
}

// Listening from import on puts this ahead of any handler that closes a popup on the same event.
let byKeyboard = false;
if (typeof window !== "undefined") {
  window.addEventListener("keydown", () => (byKeyboard = true), true);
  window.addEventListener("pointerdown", () => (byKeyboard = false), true);
}

/** Esc closes an open popup, and so does a press outside `inside`, when that is given. */
export function useDismiss(open: boolean, close: () => void, { inside, capture = false }: { inside?: RefObject<Element | null>; capture?: boolean } = {}) {
  const latest = useRef(close);
  latest.current = close;
  useEffect(() => {
    if (!open) return;
    const away = (event: Event) => {
      if (!inside!.current?.contains(event.target as Node)) latest.current();
    };
    const key = (event: globalThis.KeyboardEvent) => {
      // The command palette may lie over an open popup, and has Esc for itself.
      if (event.key === "Escape" && !(event.target instanceof Element && event.target.closest(".palette"))) latest.current();
    };
    if (inside) window.addEventListener("pointerdown", away, true);
    window.addEventListener("keydown", key, capture);
    return () => {
      window.removeEventListener("pointerdown", away, true);
      window.removeEventListener("keydown", key, capture);
    };
  }, [open, inside, capture]);
}

/** When a popup closes by keyboard, focus goes back to what opened it, unless it has moved on elsewhere. */
export function useFocusReturn(open: boolean, popup: RefObject<HTMLElement | null>, trigger: () => HTMLElement | null | undefined) {
  const opener = useRef(trigger);
  opener.current = trigger;
  useLayoutEffect(() => {
    if (!open) return;
    const element = popup.current;
    return () => {
      const focused = document.activeElement;
      if (byKeyboard && (!focused || focused === document.body || element?.contains(focused))) opener.current()?.focus({ preventScroll: true });
    };
  }, [open, popup]);
}

const menuItems = (menu: Element) => [...menu.querySelectorAll<HTMLElement>('[role^="menuitem"]')];

/** Focus a menu's checked item, else its first. */
export function focusMenu(menu: Element) {
  const items = menuItems(menu);
  (items.find((item) => item.getAttribute("aria-checked") === "true") ?? items[0])?.focus({ preventScroll: true });
}

/** A menu's keys. Enter and Space are its buttons' own; `leave` closes it before Tab moves on from the trigger. */
export function menuKeyDown(event: KeyboardEvent<HTMLElement>, leave: () => void) {
  if (event.key === "Tab") return leave();
  const items = menuItems(event.currentTarget);
  const next = moveIndex(event.key, items.indexOf(document.activeElement as HTMLElement), items.length, { wrap: true });
  if (next === null) return;
  event.preventDefault();
  items[next].focus();
}
