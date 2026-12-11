import type { ReactNode } from "react";

/** What an action about a plugin's data would do, with the buttons that answer it. */
export function PluginWarning({ message, actions }: { message: ReactNode; actions: ReactNode }) {
  return (
    <div className="plugin-warning" role="alert">
      <p>{message}</p>
      <div className="plugin-warning-actions">{actions}</div>
    </div>
  );
}
