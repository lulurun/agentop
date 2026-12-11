import type { Session } from "../api/client";
import type { useInputLock } from "../inputLock";
import { modeStore } from "../plugins/input/state";
import { InputBarShell } from "./InputBarShell";

export function InputLock({ session, guard }: { session: Session; guard: ReturnType<typeof useInputLock> }) {
  const toggle = guard.unlockable && (
    <button type="button" role="switch" aria-label={`Unlock input to ${session.display_name}`} aria-checked={!guard.locked}
      onClick={() => { if (guard.locked) modeStore.set("bar"); guard.toggle(); }}>
      {guard.locked ? "Unlock input" : "Lock input"}
    </button>
  );
  if (!guard.locked) return <div className="input-lock-notice" role="status">Direct input is unlocked.{toggle}</div>;
  return (
    <InputBarShell as="div" className="input-lock-composer" locked>
      <textarea rows={2} aria-label={`Prompt for ${session.display_name}`} disabled />
      <div className="input-lock-overlay" role="status">
        <span>Input is locked. {session.human_input_notice || "Please use the project's planning session for new requests."}</span>
        {toggle}
      </div>
    </InputBarShell>
  );
}
