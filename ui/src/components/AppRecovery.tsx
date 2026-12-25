import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { copyText, describeError, isChunkError, shortMessage, resetSavedLayout } from "../recovery";
import { ErrorBoundary, type Failure } from "./ErrorBoundary";

// Inline, with fallbacks for every variable: the stylesheet and the theme may be what failed.
const page: CSSProperties = {
  position: "fixed", inset: 0, display: "flex", alignItems: "center", justifyContent: "center", padding: 16, overflow: "auto",
  background: "var(--ink, #161b22)", color: "var(--text, #dce3ea)", font: "14px/1.5 system-ui, sans-serif",
};
const card: CSSProperties = {
  width: "min(520px, 100%)", padding: "18px 20px", boxSizing: "border-box",
  background: "var(--raised, #262e39)", border: "1px solid var(--line, #303a47)", borderLeft: "3px solid var(--failed, #ec7a68)", borderRadius: 8,
};
const button: CSSProperties = {
  padding: "6px 12px", font: "inherit", cursor: "pointer", color: "var(--text, #dce3ea)",
  background: "var(--surface, #1c222b)", border: "1px solid var(--line, #303a47)", borderRadius: 6,
};
const quiet: CSSProperties = { margin: "0 0 12px", color: "var(--quiet, #93a0af)" };

/**
 * The last resort when the app itself fails. Retry draws the app again, Reload loads the page again, and
 * nothing here does either on its own, so a failure that recurs on every load cannot loop.
 */
export function AppFailure({ failure, retry, storage }: { failure: Failure; retry?: () => void; storage?: Pick<Storage, "getItem" | "setItem" | "removeItem"> }) {
  const [copied, setCopied] = useState("");
  const [asking, setAsking] = useState(false);
  const [reset, setReset] = useState<string>("");
  // Once cleared, the app still in memory would write the old tabs back on Retry: only Reload is honest.
  const [cleared, setCleared] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  const details = describeError(failure.error, failure.stack);
  const chunk = isChunkError(failure.error);
  const store = storage ?? (() => { try { return localStorage; } catch { return undefined; } })();

  const doReset = () => {
    const result = store ? resetSavedLayout(store) : { ok: false, backedUp: false };
    if (!result.ok) return setReset("The saved tabs could not be cleared: this browser's storage is not available.");
    setCleared(true);
    setReset(
      result.empty ? "Nothing was saved in this browser, so nothing was cleared. Reload to try again."
      : result.backedUp ? "Saved tabs cleared. A copy is kept in this browser (agentop.layout.backup keeps the last 3). Reload to start with an empty layout."
      : "Saved tabs cleared, without a copy: there was no room to keep one. Reload to start with an empty layout.",
    );
  };

  return (
    <div style={page} data-app-failure>
      <div style={card} role="alert">
        <h1 ref={heading} tabIndex={-1} style={{ margin: "0 0 6px", fontSize: 18 }}>Something went wrong</h1>
        <p style={quiet}>
          {chunk ? "Part of the app could not be loaded. It may have been updated. " : "The page stopped drawing. "}
          Your sessions keep running on the service{cleared ? ". The saved tabs in this browser were cleared." : ", and your saved tabs are untouched."}
        </p>
        <p style={{ margin: "0 0 12px", wordBreak: "break-word" }}>{shortMessage(failure.error, 300)}</p>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          {retry && !cleared && <button type="button" style={button} onClick={retry}>Retry</button>}
          <button type="button" style={button} onClick={() => location.reload()}>Reload</button>
          <button type="button" style={button} onClick={() => void copyText(details).then((ok) => setCopied(ok ? "Copied" : "Could not copy: select the details below"))}>Copy details</button>
        </div>
        {copied && <p role="status" style={{ ...quiet, margin: "8px 0 0" }}>{copied}</p>}
        <details style={{ marginTop: 12 }} open={copied.startsWith("Could not")}>
          <summary style={{ cursor: "pointer" }}>Error details</summary>
          <pre tabIndex={0} style={{ margin: "8px 0 0", maxHeight: 200, overflow: "auto", whiteSpace: "pre-wrap", wordBreak: "break-word", fontSize: 12 }}>{details}</pre>
        </details>
        <div style={{ marginTop: 14, paddingTop: 12, borderTop: "1px solid var(--line, #303a47)" }}>
          {!asking ? (
            <button type="button" style={button} onClick={() => setAsking(true)}>If it keeps failing: reset saved tabs…</button>
          ) : (
            <>
              <p style={quiet}>
                This clears the open tabs, panel sizes and chosen features saved in this browser, for every service. Sessions, the service's own
                project layouts and your service sign-ins are not touched. A copy of what is cleared is kept in this browser under the key
                agentop.layout.backup, where the last 3 copies are kept.
              </p>
              {!cleared && (
                <div style={{ display: "flex", gap: 8 }}>
                  <button type="button" style={button} onClick={doReset}>Clear saved tabs</button>
                  <button type="button" style={button} onClick={() => setAsking(false)}>Cancel</button>
                </div>
              )}
              {reset && <p role="status" style={{ ...quiet, margin: "8px 0 0" }}>{reset}</p>}
            </>
          )}
        </div>
      </div>
    </div>
  );
}

/** Around the whole app: the one place a failure may blank the page, and then only into a screen that explains and offers a way out. */
export function AppBoundary({ children }: { children: ReactNode }) {
  return <ErrorBoundary fallback={(failure, retry) => <AppFailure failure={failure} retry={retry} />}>{children}</ErrorBoundary>;
}
