import { create } from "zustand";
import type { Session } from "./api/client";
import { useApp } from "./store";

const unlocked = create<{ sessions: ReadonlySet<string> }>(() => ({ sessions: new Set() }));

function key(host: string, session: Session): string {
  return JSON.stringify([host, session.id, session.created_at]);
}

/** Its owner guards human input, so a human must not replace it with an unguarded copy (Resume, Try again). */
export function inputProtected(session: Session | undefined): boolean {
  return session?.human_input === "guarded" || session?.human_input === "locked";
}

export function inputLocked(host: string, session: Session | undefined): boolean {
  return !!session && (session.human_input === "locked" ||
    session.human_input === "guarded" && !unlocked.getState().sessions.has(key(host, session)));
}

export function useInputLock(session: Session | undefined) {
  const host = useApp((s) => s.activeId);
  const id = session ? key(host, session) : "";
  const opened = unlocked((s) => s.sessions.has(id));
  return {
    locked: session?.human_input === "locked" || session?.human_input === "guarded" && !opened,
    unlockable: session?.human_input === "guarded",
    toggle() {
      if (session?.human_input !== "guarded") return;
      const sessions = new Set(unlocked.getState().sessions);
      if (sessions.has(id)) sessions.delete(id);
      else sessions.add(id);
      unlocked.setState({ sessions });
    },
  };
}
