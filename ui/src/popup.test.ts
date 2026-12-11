import { describe, expect, it } from "vitest";
import { createTypeahead, moveIndex } from "./popup";

describe("moveIndex", () => {
  const wrap = { wrap: true };
  it("moves and wraps, as a menu does", () => {
    expect(moveIndex("ArrowDown", 0, 3, wrap)).toBe(1);
    expect(moveIndex("ArrowDown", 2, 3, wrap)).toBe(0);
    expect(moveIndex("ArrowUp", 0, 3, wrap)).toBe(2);
    expect(moveIndex("Home", 2, 3, wrap)).toBe(0);
    expect(moveIndex("End", 0, 3, wrap)).toBe(2);
    expect(moveIndex("ArrowDown", -1, 3, wrap)).toBe(0);
    expect(moveIndex("ArrowUp", -1, 3, wrap)).toBe(2);
  });

  it("stops at the ends and pages by ten without wrap, as a listbox does", () => {
    expect(moveIndex("ArrowDown", 2, 3)).toBe(2);
    expect(moveIndex("ArrowUp", 0, 3)).toBe(0);
    expect(moveIndex("PageDown", 0, 30, { page: 10 })).toBe(10);
    expect(moveIndex("PageDown", 25, 30, { page: 10 })).toBe(29);
    expect(moveIndex("PageUp", 15, 30, { page: 10 })).toBe(5);
  });

  it("skips disabled items", () => {
    const enabled = (i: number) => i === 1 || i === 3;
    expect(moveIndex("Home", 3, 5, { enabled })).toBe(1);
    expect(moveIndex("End", 1, 5, { enabled })).toBe(3);
    expect(moveIndex("ArrowDown", 1, 5, { enabled })).toBe(3);
    expect(moveIndex("ArrowUp", 3, 5, { enabled })).toBe(1);
    expect(moveIndex("ArrowUp", 2, 5, { enabled })).toBe(1);
  });

  it("leaves other keys, and PageDown unless asked, alone", () => {
    expect(moveIndex("a", 0, 3)).toBeNull();
    expect(moveIndex("Enter", 0, 3)).toBeNull();
    expect(moveIndex("PageDown", 0, 3)).toBeNull();
    expect(moveIndex("ArrowDown", 0, 0)).toBeNull();
  });
});

describe("typeahead", () => {
  const labels = ["Alpha", "Beta", "Bravo", "New York", "Newt"];

  it("builds a prefix within the timeout, and starts again after it", () => {
    const find = createTypeahead(500);
    expect(find("b", labels, 0, undefined, 0)).toBe(1);
    expect(find("r", labels, 1, undefined, 100)).toBe(2);
    expect(find("a", labels, 2, undefined, 700)).toBe(0);
  });

  it("cycles on a repeated letter", () => {
    const find = createTypeahead();
    expect(find("b", labels, 0, undefined, 0)).toBe(1);
    expect(find("b", labels, 1, undefined, 1)).toBe(2);
    expect(find("b", labels, 2, undefined, 2)).toBe(1);
  });

  it("takes Space only inside a prefix", () => {
    const find = createTypeahead();
    expect(find(" ", labels, 0, undefined, 0)).toBeNull();
    let at = 0;
    [..."new "].forEach((key, i) => (at = find(key, labels, at, undefined, i + 1) ?? at));
    expect(at).toBe(3);
  });

  it("skips disabled items, and reports no match or no typing", () => {
    const find = createTypeahead();
    expect(find("b", labels, 0, (i) => i !== 1, 0)).toBe(2);
    expect(find("z", labels, 0, undefined, 1000)).toBe(-1);
    expect(find("Enter", labels, 0, undefined, 2000)).toBeNull();
  });
});
