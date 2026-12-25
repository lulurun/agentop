/** What a service measured of itself (docs/0_09_api.md 3.1), as rows: the page shows them, and the copied text is the same rows. */
import type { DiagnosticsReport } from "./api/client";
import { formatBytes, formatDuration } from "./components/format";

export interface Group {
  title: string;
  rows: [label: string, value: string][];
}

type Timing = DiagnosticsReport["loop_delay"];

const PASSES: Record<string, string> = {
  session_tick: "Looking at sessions",
  session_metadata: "Reading what sessions are doing",
  close_idle: "Closing idle sessions",
  plugin_handler: "Plugins' event handlers",
  relay_sweep: "Relay, all projects",
  relay_project: "Relay, one project",
  relay_health: "Relay, health of Workers",
  relay_state_load: "Relay, reading a project's state",
};

export function ms(value: number): string {
  if (value >= 10_000) return `${Math.round(value / 1000)} s`;
  if (value >= 1000) return `${(value / 1000).toFixed(1)} s`;
  if (value >= 10) return `${Math.round(value)} ms`;
  return `${Number(value.toFixed(value >= 1 ? 1 : 2))} ms`;
}

const count = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString("en")} ${n === 1 ? one : many}`;

function timing(t: Timing): string {
  if (!t.samples || t.p50_ms == null || t.p95_ms == null || t.p99_ms == null || t.max_ms == null) return "No samples yet";
  return `${count(t.samples, "sample")}: half within ${ms(t.p50_ms)}, 95% within ${ms(t.p95_ms)}, 99% within ${ms(t.p99_ms)}, longest ${ms(t.max_ms)}`;
}

const also = (...parts: [number, string][]) => parts.filter(([n]) => n > 0).map(([n, what]) => `; ${n.toLocaleString("en")} ${what}`).join("");

/** `before` is an earlier report, for the CPU used since. */
export function groups(now: DiagnosticsReport, before: DiagnosticsReport | null = null): Group[] {
  const { process, tmux, terminals, events, listings } = now;
  const known = <T,>(metric: string, value: T | null, show: (v: T) => string): string =>
    value != null ? show(value) : `Not available: ${now.unavailable.find((u) => u.metric === metric)?.reason ?? "the service gave no reason"}`;
  const bytes = (metric: string, value: number | null) => known(metric, value, formatBytes);

  const earlier = before && before.started_at === now.started_at && now.taken_at - before.taken_at >= 1 ? before : null;
  const cpu = process.cpu_seconds - (earlier?.process.cpu_seconds ?? 0);
  const over = earlier ? now.taken_at - earlier.taken_at : now.uptime_seconds;
  const percent = over > 0 ? `${((100 * cpu) / over).toFixed(1)}% of one core` : "No samples yet";
  const ago = (at: number) => {
    const seconds = Math.max(0, now.taken_at - at);
    return seconds < 60 ? `${Math.round(seconds)} s ago` : `${formatDuration(seconds)} ago`;
  };

  return [
    {
      title: "Service process",
      rows: [
        ["Version", `${now.service.version}${now.service.commit ? ` (${now.service.commit})` : ""}, API ${now.service.api_version}, Python ${now.service.python}, ${now.service.platform}`],
        ["Measured for", formatDuration(now.uptime_seconds)],
        ["CPU", over > 0 ? `${percent}, ${earlier ? `over the last ${Math.round(over)} s` : "since it started"}` : percent],
        ["Memory", bytes("process.memory_bytes", process.memory_bytes)],
        ["Threads", known("process.threads", process.threads, String)],
        ["Open files", known("process.open_files", process.open_files, String)],
        ["Open files allowed", known("process.open_files_limit", process.open_files_limit, (n) => n.toLocaleString("en"))],
        ["Wait for a free thread", known("process.shared_thread_wait_ms", process.shared_thread_wait_ms, ms)],
        ["Event loop delay", timing(now.loop_delay)],
      ],
    },
    {
      title: "tmux, apart from the service",
      rows: [
        ["Server memory", bytes("tmux.server_memory_bytes", tmux.server_memory_bytes)],
        ["Server CPU time", known("tmux.server_cpu_seconds", tmux.server_cpu_seconds, (s) => `${s.toFixed(1)} s since tmux started`)],
        ["Clients of open terminals", tmux.clients ? `${tmux.clients}, memory ${bytes("tmux.clients_memory_bytes", tmux.clients_memory_bytes)}` : "None open"],
      ],
    },
    {
      title: "Connections",
      rows: [
        ["Terminals open", `${terminals.open}, of which ${terminals.paused} paused and ${terminals.read_only} read-only`],
        ["Terminals opened", `${terminals.opened.toLocaleString("en")} in all`],
        ["Terminal output sent", formatBytes(terminals.sent_bytes)],
        ["Terminal input received", formatBytes(terminals.received_bytes)],
        ["Event connections", `${events.open}, longest queue ${events.longest_queue}`],
        ["History listings", `${listings.running} running, ${listings.queued} waiting`],
      ],
    },
    {
      title: "Slow operations, newest first",
      rows: now.slow.length ? now.slow.map((s) => [PASSES[s.name] ?? s.name, `${ms(s.ms)}, ${ago(s.ended_at)}`]) : [["None", `Nothing took as long as ${Object.entries(now.limits.slow_ms).map(([kind, from]) => `${ms(from)} (${kind.replaceAll("_", " ")})`).join(", ")}`]],
    },
    {
      title: "Background passes",
      rows: now.passes.map((p) => [
        PASSES[p.name] ?? p.name,
        timing(p) + (p.last_ms != null && p.last_at != null ? `; last ${ms(p.last_ms)}, ${ago(p.last_at)}` : "") + also([p.failed, "failed"], [p.running, "running now"]),
      ]),
    },
    {
      title: "Requests, most time spent first",
      rows: now.requests.routes.map((r) => [
        r.method ? `${r.method} ${r.route}` : r.route,
        timing(r) + also([r.refused, "refused"], [r.failed, "failed"], [r.unanswered, "unanswered"]),
      ]),
    },
  ];
}

export function asText(shown: Group[]): string {
  return ["agentop diagnostics", ...shown.flatMap((g) => ["", g.title, ...g.rows.map(([label, value]) => `  ${label}: ${value}`)])].join("\n") + "\n";
}
