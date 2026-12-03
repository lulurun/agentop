import { afterEach, describe, expect, it } from "vitest";
import { searchKey, searchTarget, textRanges } from "./PaneSearch";

afterEach(() => document.body.replaceChildren());

describe("pane search routing", () => {
  it("uses the physical Slash key with exactly Ctrl+Shift", () => {
    const key = (extra: KeyboardEventInit = {}) => new KeyboardEvent("keydown", { code: "Slash", key: "?", ctrlKey: true, shiftKey: true, ...extra });
    expect(searchKey(key())).toBe(true);
    for (const extra of [{ altKey: true }, { metaKey: true }, { ctrlKey: false }, { shiftKey: false }, { code: "KeyF", key: "/" }]) expect(searchKey(key(extra))).toBe(false);
  });
  it("routes direct focus to its own pane and toolbar/input-bar focus to the visible pane in that area", () => {
    document.body.innerHTML = '<section class="tab-group" data-focused="true"><button>Tab</button><div data-search-scope><input></div><div hidden data-search-scope></div><textarea></textarea></section><section class="tab-group"><div data-search-scope><input></div></section>';
    const panes = document.querySelectorAll<HTMLElement>("[data-search-scope]");
    panes[0].getClientRects = () => [{ width: 20 }] as unknown as DOMRectList;
    expect(searchTarget(panes[2].querySelector("input"))).toBe(panes[2]);
    expect(searchTarget(document.querySelector("button"))).toBe(panes[0]);
    expect(searchTarget(document.querySelector("textarea"))).toBe(panes[0]);
    expect(searchTarget(document.body)).toBe(panes[0]);
  });
  it("skips retained file panes even though they still have layout rectangles", () => {
    document.body.innerHTML = '<section class="tab-group" data-focused="true"><button>Tab</button><div hidden aria-hidden="true"><div data-search-scope><input></div></div><div data-search-scope></div></section>';
    const panes = document.querySelectorAll<HTMLElement>("[data-search-scope]");
    for (const pane of panes) pane.getClientRects = () => [{ width: 20 }] as unknown as DOMRectList;
    expect(searchTarget(document.querySelector("button"))).toBe(panes[1]);
    expect(searchTarget(panes[0].querySelector("input"))).toBe(panes[1]);
  });
});

describe("visible text matching", () => {
  const root = (html: string) => {
    const element = document.createElement("div");
    element.innerHTML = html;
    document.body.append(element);
    return element;
  };
  it("matches literals case insensitively across syntax and Markdown elements without changing markup", () => {
    const element = root('<span class="hljs-keyword">Al</span><a href="/file">PHA</a> alpha .* [a]');
    const before = element.innerHTML;
    expect(textRanges(element, "alpha").map((range) => range.toString())).toEqual(["AlPHA", "alpha"]);
    expect(textRanges(element, ".*").map((range) => range.toString())).toEqual([".*"]);
    expect(textRanges(element, "[a]")).toHaveLength(1);
    expect(element.innerHTML).toBe(before);
  });
  it("separates rendered blocks without splitting inline matches", () => {
    const element = root('<p>first</p><p>second <strong>al</strong>pha</p>');
    expect(textRanges(element, "firstsecond")).toEqual([]);
    expect(textRanges(element, "alpha")[0].toString()).toBe("alpha");
  });
  it("handles empty, missing and hidden text and preserves Unicode offsets", () => {
    const element = root('İ Alpha <span hidden>secret</span><span aria-hidden="true">gutter</span> Ωω');
    expect(textRanges(element, "")).toEqual([]);
    expect(textRanges(element, "missing")).toEqual([]);
    expect(textRanges(element, "secret")).toEqual([]);
    expect(textRanges(element, "gutter")).toEqual([]);
    expect(textRanges(element, "alpha")[0].toString()).toBe("Alpha");
    expect(textRanges(element, "ω").map((range) => range.toString())).toEqual(["Ω", "ω"]);
  });
});
