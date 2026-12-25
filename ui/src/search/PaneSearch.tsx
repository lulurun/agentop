import { useCallback, useEffect, useRef, useState, type RefObject } from "react";

export function searchKey(event: KeyboardEvent): boolean {
  return event.code === "Slash" && event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey;
}

export function searchTarget(target: EventTarget | null): HTMLElement | null {
  const element = target instanceof Element ? target : null;
  if (element?.closest("dialog")) return null;
  const direct = element?.closest<HTMLElement>("[data-search-scope]");
  if (direct && !direct.closest("[hidden], [aria-hidden='true']")) return direct;
  const area = element?.closest(".tab-group") ?? document.querySelector('.tab-group[data-focused="true"]');
  return Array.from(area?.querySelectorAll<HTMLElement>("[data-search-scope]") ?? []).find((pane) => !pane.closest("[hidden], [aria-hidden='true']") && pane.getClientRects().length > 0) ?? null;
}

export function usePaneSearch(enabled: boolean, restore?: () => void) {
  const scope = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const previous = useRef<HTMLElement | null>(null);
  const [opened, setOpened] = useState(false);
  const [query, setQuery] = useState("");
  const open = useCallback(() => {
    if (!enabled) return;
    if (document.activeElement !== input.current) previous.current = document.activeElement as HTMLElement | null;
    setOpened(true);
    input.current?.focus();
    input.current?.select();
  }, [enabled]);
  const close = () => {
    setOpened(false);
    if (previous.current?.isConnected && previous.current !== document.body) previous.current.focus();
    else if (restore) restore();
    else scope.current?.focus();
  };
  useEffect(() => {
    if (opened) input.current?.focus();
  }, [opened]);
  useEffect(() => {
    if (!enabled) setOpened(false);
    const key = (event: KeyboardEvent) => {
      if (!enabled || event.defaultPrevented || !searchKey(event) || searchTarget(event.target) !== scope.current) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      open();
    };
    window.addEventListener("keydown", key, true);
    return () => window.removeEventListener("keydown", key, true);
  }, [enabled, open]);
  return { scope, input, opened: opened && enabled, query, setQuery, open, close };
}

export function SearchBar({ search, label, count, index, navigate, note }: {
  search: ReturnType<typeof usePaneSearch>;
  label: string;
  count: number;
  index: number;
  navigate(previous: boolean): void;
  note?: string;
}) {
  return <form className="pane-search" role="search" onSubmit={(event) => { event.preventDefault(); navigate(false); }} onKeyDown={(event) => {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); search.close(); }
    if (event.key === "Enter" && event.target === search.input.current) { event.preventDefault(); navigate(event.shiftKey); }
  }}>
    <input ref={search.input} aria-label={label} placeholder="Search loaded text" value={search.query} onChange={(event) => search.setQuery(event.target.value)} />
    <span role="status">{!search.query ? "Enter search text" : count === 0 ? "No matches" : index < 0 ? `${count}+ matches` : `${index + 1} of ${count}`}</span>
    <button type="button" aria-label="Previous match" disabled={!search.query || !count} onClick={() => navigate(true)}>↑</button>
    <button type="button" aria-label="Next match" disabled={!search.query || !count} onClick={() => navigate(false)}>↓</button>
    <button type="button" aria-label="Close search" onClick={search.close}>×</button>
    {note && <small>{note}</small>}
  </form>;
}

export function textRanges(root: HTMLElement, query: string): Range[] {
  if (!query) return [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, { acceptNode(node) {
    return node.parentElement?.closest('[aria-hidden="true"], script, style, [hidden]') ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
  } });
  const nodes: { node: Text; start: number }[] = [];
  let text = "";
  let block: Element | null = null;
  while (walker.nextNode()) {
    const nextBlock = walker.currentNode.parentElement?.closest("p, h1, h2, h3, h4, h5, h6, li, td, th, pre, blockquote") ?? null;
    if (nodes.length && block !== nextBlock) text += "\n";
    block = nextBlock;
    nodes.push({ node: walker.currentNode as Text, start: text.length });
    text += walker.currentNode.textContent;
  }
  // RegExp's Unicode case folding preserves source offsets when a character's lowercase expands.
  const pattern = new RegExp(query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "giu");
  const ranges: Range[] = [];
  for (const match of text.matchAll(pattern)) {
    const start = match.index;
    const end = start + match[0].length;
    const at = (offset: number) => {
      let low = 0, high = nodes.length;
      while (low < high) {
        const mid = (low + high) >>> 1;
        if (nodes[mid].start <= offset) low = mid + 1;
        else high = mid;
      }
      return nodes[low - 1];
    };
    const first = at(start);
    const last = at(end - 1);
    if (!first || !last || start - first.start >= first.node.length || end - last.start > last.node.length) continue;
    const range = document.createRange();
    range.setStart(first.node, start - first.start);
    range.setEnd(last.node, end - last.start);
    ranges.push(range);
  }
  return ranges;
}

let nextHighlight = 0;
export function useTextMatches(scope: RefObject<HTMLDivElement | null>, query: string, opened: boolean, revision: unknown, mode: string) {
  const [ranges, setRanges] = useState<Range[]>([]);
  const [index, setIndex] = useState(0);
  const [id] = useState(() => `pane-search-${nextHighlight++}`);
  useEffect(() => {
    const root = scope.current;
    if (!root) return;
    const update = () => {
      const content = root.querySelector<HTMLElement>(".viewer-text, .markdown");
      setRanges(opened && content ? textRanges(content, query) : []);
      setIndex(0);
    };
    update();
    const observer = new MutationObserver((records) => {
      if (records.some((record) => !(record.target instanceof Element ? record.target : record.target.parentElement)?.closest(".pane-search"))) update();
    });
    observer.observe(root, { childList: true, characterData: true, subtree: true });
    return () => observer.disconnect();
  }, [scope, query, opened, revision, mode]);
  useEffect(() => {
    if (!opened || !ranges.length) return;
    const supported = typeof CSS !== "undefined" && !!CSS.highlights;
    if (supported) {
      const highlight = new Highlight();
      for (const range of ranges) highlight.add(range);
      CSS.highlights.set(id, highlight);
    }
    if (supported) CSS.highlights.set(`${id}-active`, new Highlight(...(ranges[index] ? [ranges[index]] : [])));
    const sheet = document.createElement("style");
    sheet.textContent = `::highlight(${id}) { background: var(--highlight-bg); color: var(--highlight-fg); } ::highlight(${id}-active) { background: var(--highlight-active-bg); color: var(--highlight-active-fg); }`;
    document.head.append(sheet);
    const range = ranges[index];
    if (range) {
      const rect = range.getBoundingClientRect();
      const scroll = scope.current?.querySelector<HTMLElement>(".viewer-scroll, .markdown-scroll");
      if (scroll) {
        const box = scroll.getBoundingClientRect();
        if (rect.top < box.top || rect.bottom > box.bottom) scroll.scrollTop += rect.top - box.top - box.height / 2;
        if (rect.left < box.left || rect.right > box.right) scroll.scrollLeft += rect.left - box.left - box.width / 2;
      }
    }
    return () => { if (supported) { CSS.highlights.delete(id); CSS.highlights.delete(`${id}-active`); } sheet.remove(); };
  }, [id, ranges, index, scope, opened]);
  return { count: ranges.length, index, navigate: (previous: boolean) => setIndex((current) => ranges.length ? (current + (previous ? -1 : 1) + ranges.length) % ranges.length : 0) };
}
