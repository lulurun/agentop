import type { Health, HealthEntry } from "./state";

const NAMES: Record<string, string> = {
  active: "Active", waiting_permission: "Waiting for permission", quota_exhausted: "Quota exhausted",
  possibly_stalled: "Possibly stalled", disconnected: "Disconnected", unknown: "Unknown",
};
const SUBJECTS: Record<string, string> = { paxton: "Paxton", fox: "Fox" };

/** A state or detail this app does not know, from a newer service, reads as its own words. */
const words = (id: string) => id.replaceAll("_", " ");
const time = (at: number) => new Date(at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });

function Entry({ id, entry, attention }: { id: string; entry: HealthEntry; attention: boolean }) {
  return (
    <li className="relay-health" data-state={entry.state} data-attention={attention || undefined}>
      <details open={attention || undefined}>
        <summary>{SUBJECTS[id] ?? id}: {NAMES[entry.state] ?? words(entry.state)}{entry.state !== "active" || entry.detail !== "working" ? ` (${words(entry.detail)})` : ""}</summary>
        {entry.since != null && <p>Since {time(entry.since)} · {entry.sure}</p>}
        {entry.observed_at != null && <p>Seen {time(entry.observed_at)}</p>}
        {entry.resets_at != null && entry.state === "quota_exhausted" && <p>Resets {time(entry.resets_at)}</p>}
        {entry.evidence.map((e, i) => <p key={i} className="relay-evidence">{words(e.signal)}: {e.text}</p>)}
      </details>
    </li>
  );
}

/** Each running Worker's and role's health with its evidence, those that need attention first and open. */
export function HealthList({ health }: { health: Health }) {
  const needs = new Set(health.attention);
  const rows = Object.entries(health.subjects).sort(([a], [b]) => Number(needs.has(b)) - Number(needs.has(a)));
  return (
    <ul className="relay-health-list" aria-label="Health">
      {rows.map(([id, entry]) => <Entry key={`${id}/${needs.has(id)}`} id={id} entry={entry} attention={needs.has(id)} />)}
    </ul>
  );
}
