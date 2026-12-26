import type { Session } from "../api/client";
import type { useInputLock } from "../inputLock";
import { guarded } from "../plugins/guarded";
import { UI_PLUGINS } from "../plugins/registry";
import { InputBarShell } from "./InputBarShell";

function selectTerminalInput() {
  for (const [plugin, ui] of Object.entries(UI_PLUGINS)) guarded(plugin, "input selection", () => ui.terminalInputSwitch?.select(), undefined);
}

export function InputLock({ session, guard }: { session: Session; guard: ReturnType<typeof useInputLock> }) {
  const toggle = guard.unlockable && (
    <button type="button" role="switch" aria-label={`Unlock input to ${session.display_name}`} aria-checked={!guard.locked}
      onClick={() => { if (guard.locked) selectTerminalInput(); guard.toggle(); }}>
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
