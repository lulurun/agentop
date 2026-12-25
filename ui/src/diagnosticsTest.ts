import type { DiagnosticsReport } from "./api/client";

const none = { samples: 0, mean_ms: null, p50_ms: null, p95_ms: null, p99_ms: null, max_ms: null, total_ms: 0, buckets: [] };
const some = { samples: 1200, mean_ms: 4, p50_ms: 3, p95_ms: 10, p99_ms: 20, max_ms: 1500, total_ms: 4800, buckets: [] };

export function report(over: Partial<DiagnosticsReport> = {}): DiagnosticsReport {
  return {
    format: 1, taken_at: 1000, started_at: 900, uptime_seconds: 100,
    service: { version: "7.0.0", commit: "abc1234", api_version: 2, python: "3.13.9", platform: "linux" },
    process: { cpu_seconds: 2, memory_bytes: 104857600, threads: 9, open_files: 30, open_files_limit: 1024, shared_thread_wait_ms: 0.12 },
    tmux: { server_memory_bytes: 5242880, server_cpu_seconds: 12.34, clients: 0, clients_memory_bytes: 0 },
    requests: { in_flight: 1, routes: [{ method: "GET", route: "/core/projects/{name}", refused: 2, failed: 0, unanswered: 1, ...some }] },
    loop_delay: none,
    terminals: { open: 3, paused: 1, read_only: 2, opened: 5, sent_bytes: 2048, received_bytes: 7 },
    events: { open: 1, longest_queue: 0 },
    listings: { running: 0, queued: 0 },
    passes: [{ name: "session_tick", failed: 1, running: 0, last_ms: 12, last_at: 998, ...some }, { name: "relay_sweep", failed: 0, running: 0, last_ms: null, last_at: null, ...none }],
    slow: [{ kind: "request", name: "GET /core/projects/{name}", ended_at: 880, ms: 1500 }],
    limits: { bucket_bounds_ms: [], routes: 256, slow: 50, slow_per_name: 5, slow_ms: { request: 1000 } },
    unavailable: [],
    ...over,
  };
}
