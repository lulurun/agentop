import { useEffect, useRef, useState } from "react";
import { ApiError, type DiagnosticsReport, type ServiceClient } from "../api/client";
import { asText, groups } from "../diagnostics";
import { platform } from "../platform";
import { KeyValueList, KeyValueRow } from "./KeyValue";
import { useOnScreen } from "./onScreen";

const READ_MS = 5_000;
const ROWS_SHOWN = 10;

/** What the service measured of itself, read only while unfolded and on screen. */
export function DiagnosticsSection({ client }: { client: ServiceClient }) {
  const section = useRef<HTMLElement>(null);
  const onScreen = useOnScreen(section);
  const [open, setOpen] = useState(false);
  const [all, setAll] = useState(false);
  const [report, setReport] = useState<{ now: DiagnosticsReport; before: DiagnosticsReport | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<"" | "Copied" | "Couldn't copy it">("");

  useEffect(() => {
    if (!open || !onScreen) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function read() {
      try {
        const now = await client.diagnostics(controller.signal);
        if (controller.signal.aborted) return;
        setReport((last) => ({ now, before: last?.now ?? null }));
        setError(null);
      } catch (failure) {
        if (controller.signal.aborted) return;
        if (failure instanceof ApiError && failure.status === 404) {
          setError("Not available: this service is older and doesn't report diagnostics. Update it to see them.");
          setReport(null);
          return;
        }
        setError(failure instanceof ApiError ? failure.message : "The service didn't answer.");
      }
      timer = setTimeout(() => void read(), READ_MS);
    }
    void read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [client, open, onScreen]);

  const shown = report && groups(report.now, report.before);

  async function copy() {
    if (!shown) return;
    try {
      await platform.copyText(asText(shown));
      setCopied("Copied");
    } catch {
      setCopied("Couldn't copy it");
    }
  }

  return (
    <section ref={section} className="status-section diagnostics" aria-label="Diagnostics">
      <h3>Diagnostics</h3>
      <div className="diagnostics-actions">
        <button type="button" aria-expanded={open} onClick={() => { setOpen(!open); setCopied(""); }}>
          {open ? "Hide diagnostics" : "Show diagnostics"}
        </button>
        {open && shown && <button type="button" onClick={() => void copy()}>Copy as text</button>}
        {open && <span role="status">{copied}</span>}
      </div>
      {open && (
        <>
          <p className="field-hint">
            Measured by the service since it started, and kept only in its memory. It names no project, session, path or text.
          </p>
          {error && <p className="form-error" role="alert">{error}{shown && " These are the last numbers it gave."}</p>}
          {!shown && !error && <p className="service-note">Reading…</p>}
          {shown?.map((group) => (
            <section key={group.title} aria-label={group.title}>
              <h4>{group.title}</h4>
              <KeyValueList>
                {(all ? group.rows : group.rows.slice(0, ROWS_SHOWN)).map(([label, value], i) => (
                  <KeyValueRow key={`${label}/${i}`} label={label}>{value}</KeyValueRow>
                ))}
              </KeyValueList>
              {!all && group.rows.length > ROWS_SHOWN && (
                <button type="button" onClick={() => setAll(true)}>Show all {group.rows.length}</button>
              )}
            </section>
          ))}
        </>
      )}
    </section>
  );
}
