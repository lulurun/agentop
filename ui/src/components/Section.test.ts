import { act, createElement, Fragment } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it } from "vitest";
import { useApp } from "../store";
import { Section } from "./Section";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

const show = () =>
  act(() =>
    root.render(
      createElement(Section, {
        id: "test:section",
        title: "Past sessions",
        extra: createElement("span", { className: "session-count" }, "3"),
        action: createElement(
          Fragment,
          null,
          createElement("button", { type: "button", className: "section-action", "aria-label": "Reload files" }, "↻"),
          createElement("button", { type: "button", className: "section-action" }, "Add"),
        ),
        children: createElement("p", null, "Body"),
      }),
    ),
  );
const section = () => host.querySelector<HTMLElement>(".panel-section")!;
const fold = () => host.querySelector<HTMLButtonElement>(".fold-toggle")!;
const body = () => host.querySelector<HTMLElement>(".section-body")!;

beforeEach(() => {
  localStorage.clear();
  useApp.setState({ folded: [] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

it("names the section by its title, with the badge in the fold button and the actions beside it", () => {
  show();
  expect(section().getAttribute("aria-label")).toBe("Past sessions");
  expect(fold().textContent).toBe("Past sessions3");
  expect(fold().querySelector("button")).toBeNull();
  const actions = [...host.querySelectorAll(".section-title > .section-action")];
  expect(actions.map((a) => a.getAttribute("aria-label") ?? a.textContent)).toEqual(["Reload files", "Add"]);
  expect(fold().getAttribute("aria-controls")).toBe(body().id);
});

it("folds shut without removing anything, and is remembered by id", () => {
  show();
  const kept = body().firstElementChild;
  act(() => fold().click());
  expect(fold().getAttribute("aria-expanded")).toBe("false");
  expect(body().hidden).toBe(true);
  expect(body().firstElementChild).toBe(kept);
  expect(section().getAttribute("data-folded")).toBe("true");
  expect(host.querySelectorAll(".section-title > .section-action")).toHaveLength(2);
  expect(fold().textContent).toBe("Past sessions3");
  expect(JSON.parse(localStorage.getItem("agentop.folded")!)).toEqual(["test:section"]);
  act(() => fold().click());
  expect(body().hidden).toBe(false);
  expect(JSON.parse(localStorage.getItem("agentop.folded")!)).toEqual([]);
});
