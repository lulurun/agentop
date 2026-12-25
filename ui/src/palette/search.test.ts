import { describe, expect, it } from "vitest";
import { fold, keepRows, newRows, rank, type Indexed } from "./search";

const item = (name: string, rest = "", order = 0): Indexed<string> => ({ entry: name, name: fold(name), rest: fold(rest), order });
const found = (names: (string | Indexed<string>)[], query: string) => rank(names.map((n) => (typeof n === "string" ? item(n) : n)), query);

describe("the order", () => {
  it("is exact, prefix, word start, inside, then what is beside the name", () => {
    expect(found([item("other", "a site"), "website", "my site", "site map", "site"], "site")).toEqual(["site", "site map", "my site", "website", "other"]);
  });

  it("puts the recent first among equals, and never before a better match", () => {
    expect(found([item("site a"), item("site b", "", -3), item("my site", "", -9)], "site")).toEqual(["site b", "site a", "my site"]);
  });

  it("takes a whole word beside the name before a part of one: here is not there", () => {
    const twins = [{ ...item("twin", "Session on there"), entry: "there" }, { ...item("twin", "Session on here"), entry: "here" }];
    expect(found(twins, "twin on here")).toEqual(["here", "there"]);
    expect(found(twins, "here")).toEqual(["here", "there"]);
  });

  it("finds every word wherever it is, in any order", () => {
    expect(found([item("W1", "Session in site on there"), item("W2", "Session in site on there")], "there w1")).toEqual(["W1"]);
    expect(found(["fix login"], "login fix")).toEqual(["fix login"]);
    expect(found(["fix login"], "login gone")).toEqual([]);
  });

  it("lists everything with nothing typed, or only spaces", () => {
    expect(found([item("b", "", 2), item("a", "", 1)], "  ")).toEqual(["a", "b"]);
  });
});

describe("the text", () => {
  it("is the same with or without accents, composed or not, in any case and width", () => {
    for (const query of ["resume", "RÉSUMÉ", "re\u0301sume\u0301", "ＲＥＳＵＭＥ"]) expect(found(["Résumé"], query), query).toEqual(["Résumé"]);
  });

  it("finds Japanese by either kana, and keeps a voiced one another letter", () => {
    expect(found(["セッション"], "せっしょん")).toEqual(["セッション"]);
    expect(found(["ｾｯｼｮﾝ"], "セッション")).toEqual(["ｾｯｼｮﾝ"]);
    expect(found(["画面の設計"], "設計")).toEqual(["画面の設計"]);
    expect(found(["ばら", "はら"], "はら")).toEqual(["はら"]);
  });
});

describe("rows on screen", () => {
  const entry = (id: string, stamp?: string) => ({ id, stamp });
  const all = (...list: { id: string; stamp?: string }[]) => new Map(list.map((e) => [e.id, e]));
  const ids = (rows: { entry: { id: string }; gone: boolean }[]) => rows.map((r) => r.entry.id + (r.gone ? "!" : ""));

  it("stay where they are when better ones arrive, and when one goes", () => {
    const rows = newRows([entry("b"), entry("c")], 10);
    const more = [entry("a"), entry("b"), entry("c")];
    const later = keepRows(rows, more, all(...more), 10);
    expect(ids(later)).toEqual(["b", "c", "a"]);
    expect(ids(keepRows(later, [entry("a"), entry("c")], all(entry("a"), entry("c")), 10))).toEqual(["b!", "c", "a"]);
  });

  it("remember what they were listed as", () => {
    const rows = newRows([entry("a", "1")], 10);
    const [row] = keepRows(rows, [entry("a", "2")], all(entry("a", "2")), 10);
    expect(row).toMatchObject({ entry: { stamp: "2" }, stamp: "1" });
  });
});

it("ranks 2,000 entries for one key well within a frame", () => {
  const items = Array.from({ length: 2000 }, (_, i) => item(`Fix the login page ${i} セッション`, `Session in project-${i % 40} on machine-${i % 3} running claude /home/me/code/${i}`, i % 7));
  const took = ["l", "lo", "login", "login 19", "machine-2 project-7", "せっしょん", "nothing here"].map((query) => {
    const start = performance.now();
    for (let i = 0; i < 10; i++) rank(items, query);
    return (performance.now() - start) / 10;
  });
  console.info(`2,000 entries, ms per key: ${took.map((ms) => ms.toFixed(1)).join(", ")}`);
  expect(Math.max(...took)).toBeLessThan(50);
});
