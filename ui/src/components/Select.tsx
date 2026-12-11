import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode, type Ref, type RefObject } from "react";
import { createTypeahead, moveIndex, useDismiss, useFocusReturn } from "../popup";

export interface SelectOption {
  /** A string, `""` allowed. Consumers convert numbers. */
  value: string;
  label: string;
  disabled?: boolean;
}

export interface SelectGroup {
  label: string;
  options: SelectOption[];
}

export type SelectChoice = SelectOption | SelectGroup;

export interface SelectProps {
  value: string;
  options: SelectChoice[];
  /** Called once per commit, and only when the value changed. */
  onChange(value: string): void;
  /** `bordered` for forms and filters, `ghost` for the compact feature switch and toolbars. */
  variant?: "bordered" | "ghost";
  /** A toolbar or filter trigger keeps its size on touch screens. */
  compact?: boolean;
  disabled?: boolean;
  required?: boolean;
  /** The id of the element that names it. Never wrap a Select in a `<label>`. */
  labelledBy?: string;
  "aria-label"?: string;
  className?: string;
  /** Always `system-ui`, so a theme that breaks the UI font leaves a readable way back. */
  systemFont?: boolean;
  "data-autofocus"?: boolean;
  ref?: Ref<HTMLButtonElement>;
}

const MARGIN = 8;
const GAP = 6;
const MAX_HEIGHT = 320;
const PAGE = 10;

const isGroup = (choice: SelectChoice): choice is SelectGroup => "options" in choice;

interface Item extends SelectOption {
  group: number;
}

function flatten(choices: SelectChoice[]) {
  const items: Item[] = [];
  const groups: { label: string; first: number; count: number }[] = [];
  for (const choice of choices) {
    if (isGroup(choice)) {
      groups.push({ label: choice.label, first: items.length, count: choice.options.length });
      for (const option of choice.options) items.push({ ...option, group: groups.length - 1 });
    } else items.push({ ...choice, group: -1 });
  }
  return { items, groups };
}

// One popup open at a time.
let openSelect: (() => void) | null = null;

/** Below the trigger, or above when there is more room; clamped inside the visual viewport. */
function place(trigger: HTMLElement, list: HTMLElement) {
  const rect = trigger.getBoundingClientRect();
  const view = window.visualViewport;
  const width = view?.width ?? window.innerWidth;
  const height = view?.height ?? window.innerHeight;
  const left = view?.offsetLeft ?? 0;
  const top = view?.offsetTop ?? 0;
  const scrolled = list.scrollTop;
  list.style.minWidth = `${rect.width}px`;
  list.style.maxWidth = `${Math.max(0, width - 2 * MARGIN)}px`;
  list.style.maxHeight = "none";
  const natural = list.offsetHeight;
  const below = top + height - rect.bottom - GAP - MARGIN;
  const above = rect.top - top - GAP - MARGIN;
  const downward = natural <= Math.min(MAX_HEIGHT, below) || below >= above;
  const room = Math.min(MAX_HEIGHT, Math.max(downward ? below : above, 40));
  list.style.maxHeight = `${room}px`;
  list.scrollTop = scrolled;
  const shown = Math.min(natural, room);
  list.style.top = `${downward ? rect.bottom + GAP : rect.top - GAP - shown}px`;
  const wide = list.offsetWidth;
  list.style.left = `${Math.max(left + MARGIN, Math.min(rect.left, left + width - MARGIN - wide))}px`;
}

export function Select(props: SelectProps) {
  const { value, options, onChange, variant = "bordered", compact, disabled, required, labelledBy, className, systemFont } = props;
  const { items, groups } = flatten(options);
  const id = useId();
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const trigger = useRef<HTMLButtonElement>(null);
  const layer = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const find = useRef(createTypeahead()).current;
  const enabled = (index: number) => !items[index]?.disabled;
  const selected = items.findIndex((item) => item.value === value);
  const current = selected >= 0 ? items[selected] : undefined;
  const optionId = (index: number) => `${id}-o${index}`;

  const close = useCallback(() => setOpen(false), []);
  const start = (index?: number) => {
    if (disabled || !items.some((item) => !item.disabled)) return;
    const usable = (i: number) => i >= 0 && !items[i].disabled;
    if (openSelect) openSelect();
    trigger.current?.focus({ preventScroll: true });
    setActive(index !== undefined && usable(index) ? index : usable(selected) ? selected : items.findIndex((item) => !item.disabled));
    setOpen(true);
  };
  const commit = (index: number) => {
    const item = items[index];
    if (!item || item.disabled) return;
    setOpen(false);
    if (item.value !== value) onChange(item.value);
  };

  // Esc is the trigger's to handle (Settings stays open); this is for the case where focus has left it.
  useDismiss(open, close, { inside: layer });
  useFocusReturn(open, layer, () => trigger.current);
  useEffect(() => {
    if (!open) return;
    openSelect = close;
    return () => {
      if (openSelect === close) openSelect = null;
    };
  }, [open, close]);

  // Becoming disabled or being left without anything to choose closes without a commit.
  useEffect(() => {
    if (open && (disabled || !items.some((item) => !item.disabled))) setOpen(false);
  });

  // Keep the active option when the options change, else the nearest enabled one.
  const signature = items.map((item) => `${item.value}${item.disabled ? "!" : ""}`).join("\0");
  const last = useRef({ index: -1, value: "" });
  useLayoutEffect(() => {
    if (!open) return;
    const before = last.current;
    const same = items.findIndex((item) => item.value === before.value && !item.disabled);
    if (same >= 0) return setActive(same);
    const usable = items.map((_, i) => i).filter((i) => !items[i].disabled);
    if (usable.length) setActive(usable.reduce((best, i) => (Math.abs(i - before.index) < Math.abs(best - before.index) ? i : best)));
  }, [signature]);
  useEffect(() => {
    last.current = { index: active, value: items[active]?.value ?? "" };
  }, [active, signature]);

  useLayoutEffect(() => {
    if (!open) return;
    const popup = layer.current;
    if (popup && typeof popup.showPopover === "function") {
      try {
        popup.showPopover();
      } catch {
        // already shown, or not allowed here: the fixed layer still covers the page
      }
    }
  }, [open]);

  useLayoutEffect(() => {
    if (!open) return;
    const reposition = () => {
      if (trigger.current && list.current) place(trigger.current, list.current);
    };
    // A trigger that has gone (a breakpoint hid it) takes its popup with it.
    const resized = () => {
      if (!trigger.current?.getClientRects().length) return setOpen(false);
      reposition();
    };
    reposition();
    window.addEventListener("resize", resized);
    // The list's own scrolling is not the page moving.
    const scrolledAway = (event: Event) => !list.current?.contains(event.target as Node) && reposition();
    window.addEventListener("scroll", scrolledAway, true);
    window.visualViewport?.addEventListener("resize", resized);
    window.visualViewport?.addEventListener("scroll", reposition);
    return () => {
      window.removeEventListener("resize", resized);
      window.removeEventListener("scroll", scrolledAway, true);
      window.visualViewport?.removeEventListener("resize", resized);
      window.visualViewport?.removeEventListener("scroll", reposition);
    };
  }, [open, items.length]);

  useEffect(() => {
    if (open && active >= 0) document.getElementById(optionId(active))?.scrollIntoView?.({ block: "nearest" });
  }, [open, active]);

  const typed = (event: KeyboardEvent, from: number) => {
    if (event.ctrlKey || event.metaKey || event.altKey) return null;
    return find(event.key, items.map((item) => item.label), from, enabled);
  };

  const keyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return;
    const { key } = event;
    if (!open) {
      if (event.ctrlKey || event.metaKey) return;
      if (key === "Enter" || key === " " || key === "ArrowDown" || key === "ArrowUp") {
        event.preventDefault();
        return start();
      }
      if (key === "Home" || key === "End") {
        event.preventDefault();
        const usable = items.map((_, i) => i).filter((i) => !items[i].disabled);
        return start(key === "Home" ? usable[0] : usable[usable.length - 1]);
      }
      const match = typed(event, selected);
      if (match !== null) {
        event.preventDefault();
        start(match);
      }
      return;
    }
    if (key === "Tab") return close();
    if (key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      return close();
    }
    if (event.ctrlKey || event.metaKey) return;
    if (key === "Enter" || (key === "ArrowUp" && event.altKey)) {
      event.preventDefault();
      return commit(active);
    }
    const next = moveIndex(key, active, items.length, { page: PAGE, enabled });
    if (next !== null) {
      event.preventDefault();
      return setActive(next);
    }
    const match = typed(event, active);
    if (match === null) {
      if (key !== " ") return;
      event.preventDefault();
      return commit(active);
    }
    event.preventDefault();
    if (match >= 0) setActive(match);
  };

  const row = (item: Item, index: number) => (
    <div
      key={index}
      id={optionId(index)}
      role="option"
      className="select-option"
      aria-selected={index === selected}
      aria-disabled={item.disabled || undefined}
      data-value={item.value}
      data-active={index === active || undefined}
      // Focus stays on the trigger.
      onPointerDown={(event) => event.preventDefault()}
      onPointerMove={(event) => event.pointerType === "mouse" && !item.disabled && active !== index && setActive(index)}
      onClick={() => commit(index)}
    >
      <span className="select-option-label">{item.label}</span>
      <span className="select-check" aria-hidden="true" />
    </div>
  );

  const body: ReactNode[] = [];
  let at = 0;
  for (const choice of options) {
    if (!isGroup(choice)) {
      body.push(row(items[at], at));
      at++;
      continue;
    }
    const index = groups.findIndex((group, i) => group.label === choice.label && group.first === at && i >= 0);
    const labelId = `${id}-g${index}`;
    const first = at;
    body.push(
      <div key={`g${first}`} role="group" className="select-group" aria-labelledby={labelId}>
        <div id={labelId} className="select-group-label">
          {choice.label}
        </div>
        {choice.options.map((_, i) => row(items[first + i], first + i))}
      </div>,
    );
    at += choice.options.length;
  }

  return (
    <>
      <button
        ref={(node) => {
          trigger.current = node;
          const outer = props.ref;
          if (typeof outer === "function") outer(node);
          else if (outer) (outer as { current: HTMLButtonElement | null }).current = node;
        }}
        type="button"
        role="combobox"
        className={`select-trigger${systemFont ? " select-system-font" : ""}${className ? ` ${className}` : ""}`}
        data-variant={variant}
        data-compact={compact || undefined}
        data-value={value}
        data-autofocus={props["data-autofocus"] || undefined}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? `${id}-list` : undefined}
        aria-activedescendant={open && active >= 0 ? optionId(active) : undefined}
        aria-labelledby={labelledBy}
        aria-label={props["aria-label"]}
        aria-required={required || undefined}
        disabled={disabled}
        onClick={() => (open ? close() : start())}
        onKeyDown={keyDown}
        // Space clicks on keyup in some engines: keydown already opened it.
        onKeyUp={(event) => event.key === " " && event.preventDefault()}
      >
        <span className="select-value">
          {current?.label ?? ""}
          {compact && (
            // An auto-width trigger is as wide as its longest option, like the native select it replaces.
            <span className="select-sizer" aria-hidden="true">
              {items.map((item) => (
                <span key={item.value}>{item.label}</span>
              ))}
            </span>
          )}
        </span>
        <span className="select-caret" aria-hidden="true" />
      </button>
      {open && (
        // Not a portal: inside an enclosing modal <dialog> a body portal would be inert.
        <div
          ref={layer}
          className={`select-layer${systemFont ? " select-system-font" : ""}`}
          // Where popover is missing this is a fixed layer; it never closes on press, so the click that follows lands here.
          popover="manual"
          onClick={(event) => event.target === event.currentTarget && close()}
        >
          <div ref={list} id={`${id}-list`} className="select-list" role="listbox" aria-labelledby={labelledBy} aria-label={props["aria-label"]}>
            {body}
          </div>
        </div>
      )}
    </>
  );
}

/** The visible name of a Select: clicking it opens the Select once, as a label would a field. */
export function SelectLabel({ id, target, className, children }: { id: string; target: RefObject<HTMLButtonElement | null>; className?: string; children: ReactNode }) {
  return (
    <span id={id} className={className} onClick={() => target.current?.click()}>
      {children}
    </span>
  );
}

/** A Select with its visible name beside it. An `aria-label` given keeps its own accessible name. */
export function SelectField({ label, className, ...select }: Omit<SelectProps, "labelledBy" | "ref"> & { label: ReactNode; className: string }) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  return (
    <div className={`select-field ${className}`}>
      <SelectLabel id={id} target={trigger}>
        {label}
      </SelectLabel>
      <Select {...select} ref={trigger} labelledBy={select["aria-label"] ? undefined : id} />
    </div>
  );
}
