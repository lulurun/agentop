import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { HealthList } from "./Health";
import type { HealthEntry } from "./state";

const entry = (fields: Partial<HealthEntry>): HealthEntry => ({
  state: "active", detail: "working", sure: "certain", observed_at: 1_800_000_000, since: 1_799_999_000, resets_at: null,
  evidence: [{ signal: "screen", text: "• Working (5s)", at: 1_800_000_000 }], ...fields,
});
const render = (subjects: Record<string, HealthEntry>, attention: string[]) => {
  const box = document.createElement("div");
  box.innerHTML = renderToStaticMarkup(createElement(HealthList, { health: { subjects, attention } }));
  return [...box.querySelectorAll("li")];
};

it("puts what needs attention first, open, with its evidence, since and seen times", () => {
  const rows = render({
    W1: entry({}),
    W2: entry({ state: "quota_exhausted", detail: "usage_limit", resets_at: 1_800_003_600, evidence: [{ signal: "screen", text: "limit <b>", at: 1 }] }),
  }, ["W2"]);
  expect(rows.map((r) => r.querySelector("summary")!.textContent)).toEqual(["W2: Quota exhausted (usage limit)", "W1: Active"]);
  expect(rows.map((r) => r.querySelector("details")!.open)).toEqual([true, false]);
  expect(rows[0].textContent).toMatch(/Since .*certain.*Seen .*Resets .*screen: limit <b>/);
});

it("shows one nobody looked at, and states a newer service adds", () => {
  const rows = render({
    fox: entry({ state: "unknown", detail: "not_observed", observed_at: null, since: null, evidence: [{ signal: "observer", text: "Not looked at yet", at: null }] }),
    W1: entry({ state: "on_holiday", detail: "far_away" }),
  }, []);
  expect(rows[0].textContent).toBe("Fox: Unknown (not observed)observer: Not looked at yet");
  expect(rows[1].textContent).toContain("W1: on holiday (far away)");
});
