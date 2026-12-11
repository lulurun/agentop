import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { platform } from "../platform";
import { KeyValueList, KeyValueRow } from "./KeyValue";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
});

it("draws a list of dt and dd rows, from a value or children", () => {
  act(() =>
    root.render(
      createElement(KeyValueList, {
        className: "service-facts",
        children: [
          createElement(KeyValueRow, { key: 1, label: "Tool", value: "claude" }),
          createElement(KeyValueRow, { key: 2, label: "Turns", children: [3, " of ", 10] }),
        ],
      }),
    ),
  );
  expect(host.innerHTML).toBe(
    '<dl class="service-facts"><div class="detail-row"><dt>Tool</dt><dd>claude</dd></div><div class="detail-row"><dt>Turns</dt><dd>3 of 10</dd></div></dl>',
  );
});

it("makes the value a button that copies the given text", () => {
  const copy = vi.spyOn(platform, "copyText").mockResolvedValue(undefined);
  act(() => root.render(createElement(KeyValueList, { children: createElement(KeyValueRow, { label: "Attach", value: "alpha", copy: "tmux attach -t alpha" }) })));
  expect(host.innerHTML).toBe(
    '<dl><div class="detail-row"><dt>Attach</dt><dd><button type="button" class="copyable" title="Copy">alpha</button></dd></div></dl>',
  );
  act(() => host.querySelector("button")!.click());
  expect(copy).toHaveBeenCalledWith("tmux attach -t alpha");
});
