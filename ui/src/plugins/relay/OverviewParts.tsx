import { useSyncExternalStore, type ReactNode } from "react";
import { formatDuration } from "../../components/format";
import { useOverview, type ServiceData } from "./overview";

/** One clock for the page: an age draws itself again only when its words change. */
const clock = (() => {
  const listeners = new Set<() => void>();
  let timer: ReturnType<typeof setInterval> | undefined;
  return (listener: () => void) => {
    listeners.add(listener);
    timer ??= setInterval(() => listeners.forEach((l) => l()), 5000);
    return () => {
      listeners.delete(listener);
      if (!listeners.size) {
        clearInterval(timer);
        timer = undefined;
      }
    };
  };
})();

export type Times = Pick<ServiceData, "at" | "now">;

/** Seconds since a time of the service, by its own clock and what passed here since it told it. */
export const secondsSince = ({ at, now }: Times, time: number) => now + (at == null ? 0 : (Date.now() - at) / 1000) - time;

export function ageWords(seconds: number): string {
  if (seconds < 10) return "just now";
  if (seconds < 60) return `${Math.floor(seconds / 10) * 10}s ago`;
  return `${formatDuration(seconds)} ago`;
}

/** `times` null counts from a time of this device, in ms. */
export function Age({ times, time, before = "", left }: { times: Times | null; time: number; before?: string; left?: boolean }) {
  const read = () => {
    const seconds = times ? secondsSince(times, time) : (Date.now() - time) / 1000;
    if (left) return seconds >= 0 ? "due now" : `in ${formatDuration(-seconds).toLowerCase()}`;
    return ageWords(seconds);
  };
  const text = useSyncExternalStore(clock, read);
  return <span className="ov-age">{before}{text}</span>;
}

/** A row's button: held while its Worker is looked up, and off with the reason while its service can't answer. */
export function Go({ row, off, onGo, children, label }: { row: string; off: string; onGo(): void; children: ReactNode; label?: string }) {
  const opening = useOverview((s) => (s.opening?.key === row ? s.opening : null));
  const busy = !!opening && !opening.error;
  return (
    <>
      <button type="button" className="ov-go" data-row={row} aria-label={label} aria-disabled={!!off || busy || undefined} title={off || undefined}
        onClick={() => !off && !busy && onGo()}>
        {busy ? "Opening…" : children}
      </button>
      {opening?.error && <span className="form-error ov-wide" role="alert">{opening.error}</span>}
    </>
  );
}

export interface Place {
  service: string;
  project: string;
  times: Times;
  /** Why nothing can be opened now; empty when it can. */
  off: string;
}
