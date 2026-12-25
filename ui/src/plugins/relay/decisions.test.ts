import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Connection } from "../../connections";
import { useApp } from "../../store";
import { ANSWER_MAX, keyOf, restored, useDecisions, type QuestionView } from "./decisions";
import { useOverview, type Ask, type Loaded, type ProjectBody, type Wait } from "./overview";
import { Overview } from "./OverviewPage";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

interface Call {
  method: string;
  url: URL;
  body: Record<string, unknown> | null;
  answer(found: unknown, status?: number): Promise<void>;
  fail(): Promise<void>;
}

const NOW = 1_800_000_000;
const SEEN = { revision: 1, recommendation: 1, answers: 0, stale: false };
const app = useApp.getState();
const page = useOverview.getState();
const none = useDecisions.getState();
let calls: Call[];
let container: HTMLDivElement;
let root: Root;

async function flush() {
  await act(async () => {
    for (let i = 0; i < 15; i++) await Promise.resolve();
  });
}

async function pass(ms: number) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

const connection = (id: string, fields: Partial<Connection> = {}): Connection =>
  ({ id, label: id, url: `http://${id}.test`, token: "t", clientId: "c", expiresAt: Date.now() + 1e9, issuedAt: Date.now(), ttl: 1e6, ...fields });

function wait(id: string, ask: Partial<Ask> = {}, fields: Partial<Wait> = {}): Wait {
  return { kind: "question", needs: "owner", text: `${fields.question ?? "Q1"}: Which way?`, since: NOW - 120, question: "Q1", action: "M1A1", owner_only: true, detail: "Only you can decide this.",
    ask: { service: `install-${id}`, seen: SEEN, rule: "owner", at: null, recommend: "Go left", close_as: null, needed: 70, check: null, ...ask }, ...fields };
}

function view(id: string, fields: Partial<QuestionView> = {}): QuestionView {
  return { service: `install-${id}`, project: "site", created_at: 1, id: "Q1", asked_at: NOW - 120, seen: SEEN, plan: "P1", action: { id: "M1A1", title: "Paint", status: "working" },
    question: "Which way?", recommend: "Go left", cut: false, owner_only: true, close_as: null, supersedes: null, rule: "owner", at: null, queued_plan: null, needed: 70, changed: [],
    checks: [], workers: ["W2"], state: "waiting", answer: null, cancelled: null, yours: null, ...fields };
}

const answered = (text: string, by = "owner", yours: QuestionView["yours"] = null): Partial<QuestionView> =>
  ({ state: "answered", answer: { text, by, at: NOW - 5, revision: 1 }, yours, seen: { ...SEEN, answers: 1 } });

function project(attention: Wait[], fields: Partial<Loaded> & { created_at?: number } = {}): ProjectBody {
  return {
    name: "site", created_at: 1, problem: null, as_of: null, revision: 1, loaded: true, run_state: "running", queued_plan: null, plan: null, actions: [], actions_more: 0,
    workers: [], workers_more: 0, consultations_ended: 0, usage: { noncached: null, unknown: 0, unassigned: 0, budgets: [] },
    coverage: { actions: null, workers: { measured: 0, partial: 0, unmeasured: 0 } }, issues: [], roles: {}, attention, attention_more: 0, ...fields,
  };
}

const list = (attention: Wait[], fields = {}) => ({ cursor: "", now: NOW, full: true, projects: ["site"], closed: 0, pending: [], changed: [project(attention, fields)] });

const to = (id: string, path: string) => calls.filter((c) => c.url.host === `${id}.test` && c.url.pathname.endsWith(path));
const last = (id: string, path: string) => to(id, path).at(-1)!;
const row = (id: string, q = "Q1") => container.querySelector<HTMLElement>(`[aria-label="${q} in ${id} › site"]`)!;
const button = (within: HTMLElement, label: string) => [...within.querySelectorAll("button")].find((b) => b.textContent === label)!;
const press = (within: HTMLElement, label: string) => act(async () => {
  button(within, label).focus();
  button(within, label).click();
});
const field = (id: string) => row(id).querySelector("textarea")!;

async function type(id: string, text: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field(id), text);
    field(id).dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function show(ids: string[], waits: (id: string) => Wait[] = (id) => [wait(id)]) {
  await act(async () => {
    useApp.setState({ connections: ids.map((id) => connection(id)), activeId: ids[0], scopes: {}, connectionViews: new Map() });
    root.render(createElement(Overview));
  });
  for (const id of ids) await last(id, "/overview").answer(list(waits(id)));
}

/** The service's next answer to the page. */
async function poll(id: string, attention: Wait[], fields = {}) {
  while (!to(id, "/overview").length || settled.has(last(id, "/overview"))) await pass(1000);
  await last(id, "/overview").answer(list(attention, fields));
}

async function open(id: string, found: Partial<QuestionView> = {}) {
  await press(row(id), "Decide Q1");
  await last(id, "/questions/Q1").answer(view(id, found));
}

let settled: Set<Call>;

beforeEach(() => {
  vi.useFakeTimers();
  calls = [];
  settled = new Set();
  sessionStorage.clear();
  vi.stubGlobal("fetch", (url: string, init: RequestInit) => new Promise<Response>((resolve, reject) => {
    const call: Call = {
      method: init.method!, url: new URL(url), body: init.body ? JSON.parse(String(init.body)) : null,
      answer: async (found, status = 200) => {
        settled.add(call);
        resolve(new Response(JSON.stringify(found), { status }));
        await flush();
      },
      fail: async () => {
        settled.add(call);
        reject(new TypeError("refused"));
        await flush();
      },
    };
    init.signal?.addEventListener("abort", () => { settled.add(call); reject(new DOMException("Aborted", "AbortError")); });
    calls.push(call);
  }));
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  act(() => {
    useApp.setState(app, true);
    useOverview.setState(page, true);
    useDecisions.setState({ ...none, drafts: {}, details: {} }, true);
  });
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("what the inbox says", () => {
  it("tells the recommendation, who agreed, and what happens without an answer", async () => {
    const check = { worker: "W4", tool: "codex", model: null, score: 82 };
    await show(["a"], (id) => [
      wait(id), wait(id, { rule: "taken", at: NOW + 1800, check }, { question: "Q2", owner_only: false }),
      wait(id, { rule: "check", at: NOW + 1800, check: { ...check, score: 60 } }, { question: "Q3", owner_only: false }),
      wait(id, { rule: "stale" }, { question: "Q4", owner_only: false })]);
    expect(row("a").textContent).toContain("Only you can decide");
    expect(row("a").textContent).toContain("Recommended: Go left");
    expect(row("a", "Q2").textContent).toContain("W4 (codex) agreed: 82 of 100, over 70 passes.");
    expect(row("a", "Q2").textContent).toContain("the recommendation is taken in 30m.");
    expect(row("a", "Q3").textContent).toContain("did not agree enough: 60 of 100");
    expect(row("a", "Q3").textContent).toContain("at the earliest in 30m.");
    expect(row("a", "Q4").textContent).toContain("nothing is taken without you");
    expect(container.querySelector("h3")!.textContent).toBe("Needs you (4)");
  });

  it("shows an agent's text as text", async () => {
    const nasty = "<img src=x onerror=alert(1)> [x](javascript:alert(1)) https://evil.test\n# Head";
    await show(["a"], (id) => [wait(id, { recommend: nasty }, { text: `Q1: ${nasty}` })]);
    await open("a", { question: nasty, recommend: nasty });
    expect(row("a").textContent).toContain(nasty);
    expect(row("a").querySelectorAll("img, a, h1")).toHaveLength(0);
  });

  it("answers nothing on a service from before that, and says where to", async () => {
    await show(["a"], (id) => [{ ...wait(id), ask: undefined }]);
    const old = container.querySelector<HTMLElement>("[aria-label='What needs you']")!;
    expect(old.textContent).toContain("older than answering here: answer in Paxton's session");
    expect(old.querySelector("textarea")).toBeNull();
    expect(button(old, "Open site")).toBeTruthy();
  });

  it("counts those the service left out", async () => {
    await show(["a"]);
    await poll("a", [wait("a")], { owner_more: 3 });
    expect(container.querySelector("h3")!.textContent).toBe("Needs you (1+)");
    expect(container.textContent).toContain("3 more in a › site");
  });
});

describe("answering", () => {
  it("names the service, project, question and revisions it was shown, and takes a double click once", async () => {
    await show(["a"]);
    await open("a");
    await type("a", "  Go right ");
    await act(async () => { const send = button(row("a"), "Send this answer"); send.click(); send.click(); });
    expect(to("a", "/answer")).toHaveLength(1);
    const { request, ...sent } = last("a", "/answer").body!;
    expect(sent).toEqual({ service: "install-a", created_at: 1, asked_at: NOW - 120, accept: false, answer: "Go right", seen: SEEN });
    expect(request).toMatch(/^[0-9a-f]{32}$/);
    await last("a", "/answer").answer({ repeated: false, question: view("a", answered("Go right", "owner", "current")) });
    expect(row("a").textContent).toContain("Your answer is recorded.");
    expect(container.querySelector("h3")!.textContent).toBe("Needs you (0)");
    // A list from before the answer does not bring the question back.
    await poll("a", [wait("a")]);
    expect(row("a").querySelector("textarea")).toBeNull();
    await press(row("a"), "Done");
    expect(row("a")).toBeNull();
    await poll("a", []);
    expect(useDecisions.getState().drafts).toEqual({});
  });

  it("shows a question again that waits long after its outcome was put away", async () => {
    await show(["a"]);
    await open("a");
    await type("a", "x");
    await press(row("a"), "Send this answer");
    await last("a", "/answer").answer({ repeated: false, question: view("a", answered("x", "owner", "current")) });
    await press(row("a"), "Done");
    for (let i = 0; i < 4; i++) await poll("a", [wait("a")]);
    expect(button(row("a"), "Accept the recommendation")).toBeTruthy();
  });

  it("asks once more before it accepts, and sends no text for it", async () => {
    await show(["a"]);
    await open("a", { close_as: "done", recommend: "approve done" });
    await press(row("a"), "Accept the recommendation");
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    const group = row("a").querySelector<HTMLElement>("[role=group]")!;
    expect(document.activeElement).toBe(group);
    expect(group.textContent).toContain("lets Fox close M1A1 as done");
    await press(row("a"), "Go back");
    expect(useDecisions.getState().drafts).toEqual({});
    await press(row("a"), "Accept the recommendation");
    await press(row("a"), "Record it");
    expect(last("a", "/answer").body).toMatchObject({ accept: true, answer: null });
  });

  it("sends nothing empty, too long, or accepted unread", async () => {
    await show(["a"]);
    await open("a", { cut: true });
    for (const label of ["Accept the recommendation", "Send this answer"]) await press(row("a"), label);
    await type("a", "x".repeat(ANSWER_MAX + 1));
    await press(row("a"), "Send this answer");
    expect(row("a").textContent).toContain(`this has ${ANSWER_MAX + 1}`);
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  });

  it.each([
    ["the deadline", answered("Go left", "timeout"), "Your answer was not recorded: Q1 already had one.", "Relay, taking the checked recommendation at the deadline"],
    ["another window", answered("Go up"), "Your answer was not recorded: Q1 already had one.", "Answered by the owner"],
    ["a replacement", { state: "cancelled", cancelled: { at: NOW, reason: "Replaced by Q2", replaced_by: "Q2" } }, "Your answer was not recorded: Q1 no longer waits.", "Q2 replaces it"],
  ])("says truthfully when %s came first, and keeps what was written", async (_, now, verdict, who) => {
    await show(["a"]);
    await open("a");
    await type("a", "Go right");
    await press(row("a"), "Send this answer");
    await last("a", "/answer").answer({ detail: { reason: "answered", message: "m", question: view("a", now as Partial<QuestionView>) } }, 409);
    expect(row("a").textContent).toContain(verdict);
    expect(row("a").textContent).toContain(who);
    expect(row("a").textContent).toContain("What you wrote:Go right");
    expect(document.activeElement?.closest("li")).toBe(row("a"));
  });

  it("says so when another service or project is there now", async () => {
    await show(["a"]);
    await open("a");
    await type("a", "Go right");
    await press(row("a"), "Send this answer");
    await last("a", "/answer").answer({ detail: { reason: "service", message: "Another agentop service answers at this address now", question: null } }, 409);
    expect(row("a").textContent).toContain("Not recorded. Another agentop service answers at this address now.");
    expect(row("a").textContent).toContain("Go right");
  });

  it("goes back to the text after a plain refusal", async () => {
    await show(["a"]);
    await open("a");
    await type("a", "Go right");
    await press(row("a"), "Send this answer");
    await last("a", "/answer").answer({ detail: "The Relay lock stayed busy for 60s. Retry shortly." }, 409);
    expect(row("a").querySelector("[role=alert]")!.textContent).toContain("Not recorded. The Relay lock stayed busy");
    expect(field("a").value).toBe("Go right");
  });
});

describe("a lost reply", () => {
  async function lose() {
    await show(["a"]);
    await open("a");
    await type("a", "Go right");
    await press(row("a"), "Send this answer");
    await last("a", "/answer").fail();
    expect(row("a").textContent).toContain("Whether the answer was recorded is not known yet");
    return last("a", "/answer").body!;
  }

  it("asks what became of it, and sends the very same again", async () => {
    const first = await lose();
    const asked = last("a", "/questions/Q1");
    expect(asked.url.searchParams.get("request")).toBe(first.request);
    await asked.answer(view("a"));
    expect(row("a").textContent).toContain("The service has not recorded it so far.");
    expect(row("a").querySelector("textarea")).toBeNull();
    await press(row("a"), "Send it again");
    expect(last("a", "/answer").body).toEqual(first);
    await last("a", "/answer").answer({ repeated: true, question: view("a", answered("Go right", "owner", "current")) });
    expect(row("a").textContent).toContain("Your answer is recorded.");
  });

  it("finds it recorded once the service is back, by itself", async () => {
    const first = await lose();
    await last("a", "/questions/Q1").fail();
    await poll("a", []);
    expect(last("a", "/questions/Q1").url.searchParams.get("request")).toBe(first.request);
    await last("a", "/questions/Q1").answer(view("a", answered("Go right", "owner", "current")));
    expect(row("a").textContent).toContain("Your answer is recorded.");
    expect(to("a", "/answer")).toHaveLength(1);
  });

  it("says when the service took another one meanwhile", async () => {
    await lose();
    await last("a", "/questions/Q1").answer(view("a", answered("Go left", "timeout")));
    expect(row("a").textContent).toContain("Your answer was not recorded: Q1 already had one.");
  });

  it("gives up on a reply after its time, and does not call it refused", async () => {
    await show(["a"]);
    await open("a");
    await type("a", "Go right");
    await press(row("a"), "Send this answer");
    await pass(20_500);
    expect(row("a").textContent).toContain("did not answer within 20 s. Whether the answer was recorded is not known yet");
  });
});

describe("a draft", () => {
  it("survives refreshes, a lost connection and a reload, and is never another question's", async () => {
    await show(["a", "b"]);
    await open("a");
    await open("b");
    await type("a", "For a only");
    expect(field("b").value).toBe("");
    const box = field("a");
    await poll("a", [wait("a"), wait("a", {}, { question: "Q2", since: NOW - 500 })]);
    expect(field("a")).toBe(box);
    expect(box.value).toBe("For a only");
    await pass(5000);
    await last("a", "/overview").fail();
    expect(field("a")).toBe(box);
    expect(button(row("a"), "Send this answer").getAttribute("aria-disabled")).toBe("true");
    expect(button(row("b"), "Accept the recommendation").getAttribute("aria-disabled")).toBeNull();

    const [[key, kept]] = Object.entries(restored(sessionStorage.getItem("agentop.relay-answers")));
    expect(kept).toMatchObject({ text: "For a only", step: "edit", target: { connection: "a", service: "install-a", project: "site", created_at: 1, question: "Q1" } });
    expect(key).toBe(keyOf(kept.target));
    expect(restored(JSON.stringify({ [key]: { ...kept, step: "sending" } }))[key].step).toBe("unsure");
    expect(restored(JSON.stringify({ other: kept }))).toEqual({});
    expect(restored("{")).toEqual({});
  });

  it("is not sent to a changed question until that was read", async () => {
    await show(["a"]);
    await open("a");
    await type("a", "Go right");
    const seen = { ...SEEN, recommendation: 2 };
    await poll("a", [wait("a", { seen, recommend: "Go back" })]);
    await last("a", "/questions/Q1").answer(view("a", { seen, recommend: "Go back" }));
    expect(row("a").textContent).toContain("Q1 changed since you began.");
    expect(row("a").textContent).toContain("The recommendation was:Go left");
    await press(row("a"), "Send this answer");
    await press(row("a"), "Accept the recommendation");
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    expect(field("a").value).toBe("Go right");
    await press(row("a"), "I have read it");
    await press(row("a"), "Send this answer");
    expect(last("a", "/answer").body).toMatchObject({ answer: "Go right", seen });
  });

  it("is refused by the service when it changed on the way, and then shows what changed", async () => {
    await show(["a"]);
    await open("a");
    await press(row("a"), "Accept the recommendation");
    await press(row("a"), "Record it");
    const now = view("a", { seen: { ...SEEN, recommendation: 2 }, recommend: "Go back" });
    await last("a", "/answer").answer({ detail: { reason: "changed", message: "Its recommendation changed since you saw it", question: now } }, 409);
    expect(row("a").textContent).toContain("Not recorded. Its recommendation changed since you saw it.");
    expect(row("a").querySelector("[role=group]")).toBeNull();
    expect(row("a").textContent).toContain("Go back");
  });

  it("stays when its question is settled elsewhere, with what became of that", async () => {
    await show(["a"]);
    await open("a");
    await type("a", "Go right");
    await poll("a", [wait("a", {}, { question: "Q2" })]);
    await last("a", "/questions/Q1").answer(view("a", { state: "cancelled", cancelled: { at: NOW, reason: "Replaced by Q2", replaced_by: "Q2" } }));
    expect(row("a").textContent).toContain("Your answer was not sent: Q1 no longer waits.");
    expect(row("a").textContent).toContain("What you wrote:Go right");
    expect(row("a", "Q2").textContent).toContain("Recommended: Go left");
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  });

  it.each([
    ["project", (id: string) => [[wait(id)], { created_at: 2 }]],
    ["question", (id: string) => [[wait(id, {}, { since: NOW - 60 })], {}]],
    ["service", (id: string) => [[wait(id, { service: "install-other" })], {}]],
  ] as [string, (id: string) => [Wait[], object]][])("does not move to another %s of the same name", async (_, next) => {
    await show(["a"]);
    await open("a");
    await type("a", "Go right");
    await poll("a", ...next("a"));
    const rows = [...container.querySelectorAll<HTMLElement>("[aria-label='Q1 in a › site']")];
    expect(rows).toHaveLength(2);
    const elsewhere = calls.filter((c) => c.url.pathname.endsWith("/questions/Q1") && !settled.has(c));
    const now = { service: view("a"), other: view("a", { created_at: 2, asked_at: NOW - 60 }) };
    for (const call of elsewhere) await call.answer(now.other);
    expect(container.textContent).toContain("The question this was written for is gone");
    expect(container.querySelectorAll("textarea")).toHaveLength(0);
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  });

  it("goes with its service", async () => {
    await show(["a", "b"]);
    await open("a");
    await type("a", "Go right");
    await act(async () => useApp.setState({ connections: [connection("b")], activeId: "b" }));
    expect(useDecisions.getState().drafts).toEqual({});
    expect(sessionStorage.length).toBe(0);
  });
});

it("lists settled questions only once asked, with who and when", async () => {
  await show(["a"], () => []);
  await poll("a", [], { settled: { count: 21, at: NOW } });
  expect(to("a", "/settled")).toHaveLength(0);
  await press(container, "21 settled questions");
  await last("a", "/settled").answer({ more: 1, questions: [
    { id: "Q9", action: "M1A1", question: "Late?", owner_only: false, ...answered("Go left", "timeout") },
    { id: "Q8", action: null, question: "Old?", owner_only: false, state: "cancelled", answer: null, cancelled: { at: NOW - 60, reason: "Not needed", replaced_by: null } }] });
  const found = container.querySelector("[aria-label='Settled questions of site']")!.textContent!;
  expect(found).toContain("Q9 (M1A1): Late?Answered by Relay, taking the checked recommendation at the deadline, just now:Go left");
  expect(found).toContain("Q8: Old?Cancelled 1m ago: Not needed");
  expect(found).toContain("and 1 older ones");
});
