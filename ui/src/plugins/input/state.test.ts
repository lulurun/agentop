import { beforeEach, describe, expect, it } from "vitest";
import { afterPrefix, contextLabel, KEYS, loadDraft, loadMode, saveDraft } from "./state";

describe("Input bar state", () => {
  beforeEach(() => localStorage.clear());

  it("shows until the device chooses the terminal", () => {
    expect(loadMode()).toBe("bar");
    localStorage.setItem("agentop.input.mode", "terminal");
    expect(loadMode()).toBe("terminal");
    localStorage.setItem("agentop.input.mode", "nonsense");
    expect(loadMode()).toBe("bar");
  });

  it("keeps each session's unsent text, and forgets it once empty", () => {
    saveDraft("a", "half a prompt");
    expect(loadDraft("a")).toBe("half a prompt");
    expect(loadDraft("b")).toBe("");
    saveDraft("a", "");
    expect(localStorage.getItem("agentop.input.draft.a")).toBeNull();
  });

  it("types the tmux prefix, then the text or key, with no Enter", () => {
    expect(afterPrefix("c")).toBe("\x02c");
    const bytes = Object.fromEntries(KEYS.map(([key, , , sent]) => [key, sent]));
    expect(afterPrefix(bytes["2"])).toBe("\x022");
    expect(bytes.up).toBe("\x1b[A");
  });

  it("labels the context warning only when the service says it is over the limit", () => {
    const usage = (tokens: number | null, warn: boolean) => ({
      tokens, window: tokens === null ? null : 200_000, percent: tokens === null ? null : (100 * tokens) / 200_000, warn_above: 60, warn,
    });
    expect(contextLabel(null)).toBeNull();
    expect(contextLabel(usage(null, false))).toBeNull();
    expect(contextLabel(usage(120_000, false))).toBeNull();
    expect(contextLabel(usage(120_001, true))).toBe(">60%");
    expect(contextLabel(usage(145_000, true))).toBe("72%");
  });
});
