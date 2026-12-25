import { describe, expect, it } from "vitest";
import type { DiagnosticsReport } from "./api/client";
import { asText, groups, ms } from "./diagnostics";
import { report } from "./diagnosticsTest";

const value = (r: DiagnosticsReport, label: string, before?: DiagnosticsReport) =>
  groups(r, before).flatMap((g) => g.rows).find(([l]) => l === label)?.[1];

describe("diagnostics", () => {
  it("says how many samples percentiles come from, or that there are none", () => {
    expect(value(report(), "Looking at sessions")).toBe("1,200 samples: half within 3 ms, 95% within 10 ms, 99% within 20 ms, longest 1.5 s; last 12 ms, 2 s ago; 1 failed");
    expect(value(report(), "Relay, all projects")).toBe("No samples yet");
    expect(value(report(), "Event loop delay")).toBe("No samples yet");
  });

  it("says why a number is missing, never 0", () => {
    const process = { ...report().process, memory_bytes: null, open_files: null };
    const r = report({ process, unavailable: [{ metric: "process.memory_bytes", reason: "This platform does not give it" }] });
    expect(value(r, "Memory")).toBe("Not available: This platform does not give it");
    expect(value(r, "Open files")).toBe("Not available: the service gave no reason");
  });

  it("gives the CPU since the report before, unless the service restarted meanwhile", () => {
    const later = report({ taken_at: 1010, uptime_seconds: 110, process: { ...report().process, cpu_seconds: 2.5 } });
    expect(value(later, "CPU", report())).toBe("5.0% of one core, over the last 10 s");
    expect(value(report(), "CPU")).toBe("2.0% of one core, since it started");
    expect(value(later, "CPU", report({ started_at: 1 }))).toContain("since it started");
  });

  it("copies the very rows that are shown", () => {
    const shown = groups(report());
    const text = asText(shown);
    for (const [label, v] of shown.flatMap((g) => g.rows)) expect(text).toContain(`${label}: ${v}`);
    expect(text).toContain("GET /core/projects/{name}: 1,200 samples");
    expect(text).toContain("2 refused; 1 unanswered");
  });

  it("writes durations by their size", () => {
    expect([0.123, 2.5, 12.4, 1500, 45_000].map(ms)).toEqual(["0.12 ms", "2.5 ms", "12 ms", "1.5 s", "45 s"]);
  });
});
