export interface Round {
  round: number;
  sent_at?: number | null;
  reported_at?: number | null;
  summary?: string | null;
  blocked?: boolean;
  artifact_present?: boolean | null;
  feedback?: string | null;
}

export interface TaskInput {
  goal: string;
  accept: string[];
  artifact: string;
  brief: string | null;
}

/** A past-outcome record of one tool and model; a number Relay does not know is null, never 0. */
export interface Outcomes {
  counted: number;
  needed: number;
  first_round: number;
}

export interface Considered {
  provider: string;
  model: string | null;
  outcome: string;
  detail?: string | null;
  quota?: { used_percent: number | null; age_seconds: number | null };
  outcomes?: Outcomes | null;
}

export interface TaskRow {
  id: string;
  generation: number;
  action: string | null;
  unlinked: boolean;
  session: string | null;
  tool: string | null;
  model: string | null;
  status: string | null;
  state: string;
  blocked: boolean;
  opened_at: number | null;
  opened_approx: boolean;
  closed_at: number | null;
  closed_approx: boolean;
  input: TaskInput | null;
  rounds: Round[];
  checked: string | null;
  note: string | null;
  sources: string[];
  raw: string | null;
  /** Why this tool and model: one line, and since outcomes are counted, the record behind it. */
  selection?: string | null;
  selection_basis?: { choice?: { sentence: string; considered: Considered[] } } | null;
}

/** What one considered tool's line says after its name. */
export function consideredText(c: Considered): string {
  const age = c.quota?.age_seconds;
  const past = c.outcomes?.counted
    ? `${c.outcomes.first_round} of ${c.outcomes.counted} past Workers signed off first time${c.outcomes.counted < c.outcomes.needed ? ` (too few to count: ${c.outcomes.needed} needed)` : ""}`
    : c.outcomes !== undefined && "no comparable past Workers";
  return [c.outcome.replace("-", " "), c.detail, age != null && `quota read ${age} s before`, past].filter(Boolean).join(" · ");
}

export interface NoteRow {
  id: string;
  action: string;
  by: string;
  recorded: string;
  recorded_at: number | null;
  body: string;
}

/** A result file of an action: its task's artifact, or a results/ file with the action's exact P{N}_M{m}A{a}_ prefix. */
export interface ResultFile {
  name: string;
  /** Relative to the project folder. */
  path: string;
  task: string | null;
  kind: "artifact" | "supporting";
  size: number | null;
  problem: "missing" | "outside" | "folder" | "unsupported" | "empty" | null;
}

export interface ActionResults {
  ref: string;
  title: string | null;
  status: string | null;
  results: ResultFile[];
  /** Results past the ones listed. */
  more?: number;
}

export interface Progress {
  project: string;
  generations: number[];
  current: number;
  generation: number;
  fallback: boolean;
  direction: string | null;
  direction_placeholder: boolean;
  plan: string | null;
  active: TaskRow[];
  completed: TaskRow[];
  notes: NoteRow[];
  issues: string[];
  missing: { track: boolean; direction: boolean; plan: boolean; executions: boolean };
  legacy: boolean;
  actions?: ActionResults[];
  results_truncated?: boolean;
}

const PROBLEMS: Record<NonNullable<ResultFile["problem"]>, string> = {
  missing: "not written",
  outside: "leads outside the project, not shown",
  folder: "folder",
  unsupported: "not a regular file",
  empty: "empty",
};

/** Only a file inside the project that is there can be opened; an empty one opens too, and says so. */
export function canOpen(file: ResultFile): boolean {
  return file.problem === null || file.problem === "empty";
}

/** What the list says beside a result's name: whose it is, its size, and why it can't be opened. */
export function resultMeta(file: ResultFile): string {
  const parts = [file.kind === "artifact" ? `artifact of ${file.task}` : "supporting"];
  if (file.problem) parts.push(PROBLEMS[file.problem]);
  else if (file.size != null) parts.push(formatBytes(file.size));
  return parts.join(" · ");
}

export function formatBytes(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}

export function progressPath(project: string, generation: number | null): string {
  const path = `/projects/${encodeURIComponent(project)}/progress`;
  return generation ? `${path}?generation=${generation}` : path;
}

/** Which direction the viewer shows: the current one while following it, else the one picked. */
export interface Choice {
  follow: boolean;
  generation: number | null;
}

/** The choice after a response: following moves to a new current direction; a picked one that is gone falls back to following. */
export function chosenAfter(choice: Choice, response: Progress): Choice {
  if (choice.follow || response.fallback) return { follow: true, generation: response.current || null };
  return choice;
}

export function pick(generation: number, current: number): Choice {
  return { follow: generation === current, generation };
}

/** Requests of which only the newest one's answer is used; the ones before it are aborted. */
export function latestOnly() {
  let newest: AbortController | undefined;
  return {
    begin() {
      newest?.abort();
      const { signal } = (newest = new AbortController());
      return Object.assign(() => !signal.aborted, { signal });
    },
    cancel() {
      newest?.abort();
    },
  };
}

export function when(at: number | null | undefined, approximate = false): string {
  if (at == null) return "Unknown time";
  const text = new Date(at * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: approximate ? "short" : "medium" });
  return approximate ? `about ${text}` : text;
}

export const STATE_LABELS: Record<string, string> = {
  "awaiting report": "Awaiting report",
  "awaiting review": "Awaiting review",
  accepted: "Accepted",
  failed: "Failed",
  unknown: "Unknown",
};

export function stateLabel(row: TaskRow): string {
  const label = STATE_LABELS[row.state] ?? row.state;
  return row.blocked ? `${label} (blocked)` : label;
}

/** One action's place in Executions: its tasks, result files and notes. `ref` is null for unlinked tasks. */
export interface ActionGroup {
  ref: string | null;
  title: string | null;
  status: string | null;
  active: TaskRow[];
  completed: TaskRow[];
  results: ResultFile[];
  more: number;
  notes: NoteRow[];
}

/** Newest closure first, unknown times last; for a sort, which is stable, so ties keep the service's order. */
export function newestClosure(a: TaskRow, b: TaskRow): number {
  if ((a.closed_at == null) !== (b.closed_at == null)) return a.closed_at == null ? 1 : -1;
  return (b.closed_at ?? 0) - (a.closed_at ?? 0);
}

export function actionCompletion(group: ActionGroup): { at: number | null; approximate: boolean } {
  let at: number | null = null;
  let approximate = false;
  for (const row of group.completed) {
    if (row.closed_at != null && (at == null || row.closed_at > at)) {
      at = row.closed_at;
      approximate = row.closed_approx;
    }
  }
  if (group.status === "done") {
    for (const note of group.notes) {
      if (note.recorded_at != null && (at == null || note.recorded_at > at)) {
        at = note.recorded_at;
        approximate = true;
      }
    }
  }
  return { at, approximate };
}

/** Active work first, then newest action completion; unknown times and ties keep the base order. */
export function byLatestClosure(groups: ActionGroup[]): ActionGroup[] {
  return groups
    .map((g, i) => {
      const { at } = actionCompletion(g);
      return { g, i, rank: g.active.length ? 0 : at != null ? 1 : 2, at: at ?? 0 };
    })
    .sort((a, b) => a.rank - b.rank || (a.rank === 1 ? b.at - a.at : 0) || a.i - b.i)
    .map(({ g }) => g);
}

function refOrder(ref: string): [number, number] {
  const m = /^M(\d+)A(\d+)$/.exec(ref);
  return m ? [Number(m[1]), Number(m[2])] : [Infinity, Infinity];
}

/** Every record grouped by action: the plan's order first, then actions only records name, then unlinked tasks. */
export function byAction(data: Progress): ActionGroup[] {
  const groups = new Map<string, ActionGroup>();
  const blank = (ref: string | null): ActionGroup =>
    ({ ref, title: null, status: null, active: [], completed: [], results: [], more: 0, notes: [] });
  for (const a of data.actions ?? []) {
    groups.set(a.ref, { ...blank(a.ref), title: a.title, status: a.status, results: a.results, more: a.more ?? 0 });
  }
  const extra = new Map<string, ActionGroup>();
  const unlinked = blank(null);
  const group = (ref: string | null) => {
    if (!ref) return unlinked;
    let g = groups.get(ref) ?? extra.get(ref);
    if (!g) extra.set(ref, (g = blank(ref)));
    return g;
  };
  for (const row of data.active) group(row.unlinked ? null : row.action).active.push(row);
  for (const row of data.completed) group(row.unlinked ? null : row.action).completed.push(row);
  for (const note of data.notes) group(note.action).notes.push(note);
  for (const g of [...groups.values(), ...extra.values(), unlinked]) g.completed.sort(newestClosure);
  const later = [...extra.values()].sort((a, b) => {
    const [x, y] = [refOrder(a.ref!), refOrder(b.ref!)];
    return x[0] - y[0] || x[1] - y[1] || a.ref!.localeCompare(b.ref!);
  });
  const all = [...groups.values(), ...later];
  if (unlinked.active.length || unlinked.completed.length || unlinked.notes.length) all.push(unlinked);
  return all;
}
