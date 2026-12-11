import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { themeRuntime } from "../theme/runtime";
import { describeError, inspectFile, storageProblem } from "../theme/importer";
import { themeKey } from "../theme/grammar";
import type { ThemeRecord } from "../theme/storage";
import { PluginWarning } from "./PluginWarning";
import { SelectField } from "./Select";

type Message = { kind: "error" | "info"; text: string; items?: string[] };
type Replace = { name: string; id: string; bytes: Uint8Array<ArrayBuffer> };

const subscribe = (listener: () => void) => themeRuntime.subscribe(listener);
const snapshot = () => themeRuntime.snapshot();

function useThemeState() {
  const stamp = useSyncExternalStore(subscribe, snapshot);
  let id = "default";
  let pending: string | null = null;
  try {
    id = localStorage.getItem("agentop.themeId") || "default";
    const raw = localStorage.getItem("agentop.themePending");
    if (raw !== null) {
      const found = JSON.parse(raw) as { id: string; rev: string; inst: number };
      pending = themeKey(found);
    }
  } catch {
    pending = null;
  }
  return { stamp, active: id, pending, pendingAny: pending !== null || stamp.split("|")[1] !== "" };
}

function labels(records: ThemeRecord[]) {
  return records.map((record) => ({
    record,
    label: records.filter((other) => other.name === record.name).length > 1 ? `${record.name} (${record.id})` : record.name,
  }));
}

export function ThemeSettings() {
  const state = useThemeState();
  const [records, setRecords] = useState<ThemeRecord[]>([]);
  const [message, setMessage] = useState<Message | null>(null);
  const [replace, setReplace] = useState<Replace | null>(null);
  const [removing, setRemoving] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [refocus, setRefocus] = useState(false);
  const file = useRef<HTMLInputElement>(null);
  const importButton = useRef<HTMLButtonElement>(null);
  const cancelReplace = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLUListElement>(null);

  useEffect(() => {
    let live = true;
    themeRuntime.list().then(
      (found) => live && setRecords(found.sort((a, b) => a.name.localeCompare(b.name))),
      (error: unknown) => live && setMessage({ kind: "error", text: `Installed themes cannot be listed. ${describeError(error)}` }),
    );
    return () => { live = false; };
  }, [state.stamp]);

  useEffect(() => {
    if (refocus && !busy) {
      importButton.current?.focus();
      setRefocus(false);
    }
  }, [refocus, busy]);

  useEffect(() => { if (replace) cancelReplace.current?.focus(); }, [replace]);

  const pending = state.pendingAny;
  const shown = pending && state.pending ? state.pending : state.active;
  const named = labels(records);

  async function run(work: () => Promise<void>): Promise<void> {
    setBusy(true);
    try {
      await work();
    } catch (error) {
      setMessage({ kind: "error", text: `Nothing changed. ${describeError(error)}` });
    } finally {
      setBusy(false);
    }
  }

  async function install(bytes: Uint8Array<ArrayBuffer>, allowReplace: boolean) {
    const outcome = await themeRuntime.install(bytes, allowReplace);
    if (outcome === "replace") {
      const theme = themeRuntime.inspect(bytes);
      setReplace({ name: theme.name, id: theme.id, bytes });
      setMessage({ kind: "info", text: `A theme with the ID "${theme.id}" is already installed.` });
    } else if (outcome === "unchanged") setMessage({ kind: "info", text: "That theme is already installed with identical contents. Nothing changed." });
    else if (outcome === "busy") setMessage({ kind: "error", text: "Another theme review is in progress, here or in another tab. Nothing changed." });
    else if (outcome === "pending") setMessage((current) => current?.kind === "info" ? { ...current, text: `${current.text} Confirm within 15 seconds to keep it.` } : current);
  }

  function pickFile(files: FileList | null) {
    const chosen = files?.[0];
    if (file.current) file.current.value = "";
    if (!chosen || busy) return;
    setReplace(null);
    setMessage(null);
    const problem = storageProblem();
    if (problem) {
      setMessage({ kind: "error", text: `${problem} Nothing changed; Default stays.` });
      return;
    }
    void run(async () => {
      const result = await inspectFile(chosen);
      if (!result.ok) {
        setMessage({ kind: "error", text: result.message, items: result.details });
        return;
      }
      const { theme, inherited } = result;
      const notes = [...theme.warnings];
      setMessage({
        kind: "info",
        text: `Reviewing "${theme.name}".` + (inherited.length ? ` ${inherited.length} pairs keep the contrast limits Default already has; they are not made worse.` : ""),
        items: notes.length ? [`Ignored (unknown to this version):`, ...notes] : undefined,
      });
      await install(result.bytes, false);
    });
  }

  function choose(value: string) {
    setMessage(null);
    void run(async () => {
      if (value !== "default" && storageProblem()) throw new Error(storageProblem()!);
      const accepted = await themeRuntime.select(value);
      if (!accepted && value !== "default") setMessage({ kind: "error", text: "Another theme review is in progress, or that theme could not be applied. Nothing changed." });
    });
  }

  function exportTheme(record: ThemeRecord) {
    const url = URL.createObjectURL(new Blob([record.bytes], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `${record.id}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function remove(record: ThemeRecord) {
    setRemoving(null);
    setMessage(null);
    void run(async () => {
      if (pending) throw new Error("Finish or revert the theme review first.");
      const key = themeKey(record);
      if (state.active === key || state.active.startsWith(`${record.id}@`)) await themeRuntime.select("default");
      await themeRuntime.remove(record.id);
      setMessage({ kind: "info", text: `Removed "${record.name}".` });
    }).then(() => setRefocus(true));
  }

  return (
    <div className="theme-settings">
      <SelectField
        className="settings-field"
        label="Theme"
        systemFont
        value={shown}
        options={[
          { value: "default", label: "Default" },
          ...named.map(({ record, label }) => ({ value: themeKey(record), label, disabled: pending })),
        ]}
        onChange={choose}
      />
      <div className="theme-actions">
        <button type="button" ref={importButton} disabled={pending || busy} onClick={() => file.current?.click()}>
          Import theme…
        </button>
        <input ref={file} type="file" hidden accept=".json,application/json" aria-label="Theme file" onChange={(event) => pickFile(event.target.files)} />
      </div>
      {pending && <p className="settings-note" role="status">A theme is waiting for confirmation. Import, removal and choosing another theme wait until it is confirmed or reverted; Default is always available.</p>}
      {replace && (
        <PluginWarning
          message={`"${replace.name}" would replace the installed theme with the ID "${replace.id}". It is previewed first, and the installed one stays until you confirm.`}
          actions={
            <>
              <button type="button" ref={cancelReplace} onClick={() => { setReplace(null); importButton.current?.focus(); }}>Cancel</button>
              <button type="button" onClick={() => { const next = replace; setReplace(null); void run(() => install(next.bytes, true)); }}>Apply and review</button>
            </>
          }
        />
      )}
      {message && (
        <div className="theme-message" role={message.kind === "error" ? "alert" : "status"} data-kind={message.kind}>
          <p>{message.text}</p>
          {message.items && message.items.length > 0 && <ul>{message.items.map((item, index) => <li key={index}>{item}</li>)}</ul>}
        </div>
      )}
      {named.length > 0 && (
        <ul className="theme-list" aria-label="Installed themes" ref={list}>
          {named.map(({ record, label }) => (
            <li key={record.id}>
              <span className="theme-name">{label}</span>
              <button type="button" aria-label={`Export ${label}`} onClick={() => exportTheme(record)}>Export</button>
              <button type="button" aria-label={`Remove ${label}`} data-remove={record.id} disabled={pending || busy} onClick={() => setRemoving(record.id)}>Remove</button>
            </li>
          ))}
        </ul>
      )}
      {removing && (() => {
        const record = records.find((item) => item.id === removing);
        if (!record) return null;
        const label = named.find((item) => item.record === record)?.label ?? record.name;
        return (
          <PluginWarning
            message={`Remove "${label}" from this browser? ${state.active.startsWith(`${record.id}@`) ? "It is in use, so Default is restored first. " : ""}Importing the file again brings it back.`}
            actions={
              <>
                <button type="button" autoFocus onClick={() => {
                  setRemoving(null);
                  list.current?.querySelector<HTMLElement>(`[data-remove="${record.id}"]`)?.focus();
                }}>Cancel</button>
                <button type="button" onClick={() => remove(record)}>Remove</button>
              </>
            }
          />
        );
      })()}
      <p className="settings-note">
        Themes are kept in this browser for this address only: the same host, port and scheme. Another address, another browser, or the desktop app on a different port needs the theme imported again. A theme is a data file; it cannot run code or load anything from the network.
      </p>
    </div>
  );
}
