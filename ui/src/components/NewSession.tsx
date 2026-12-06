import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, type DirListing, type StartTool } from "../api/client";
import { useStartSettings } from "../startSettings";
import { activeCount, ownerOf, useActiveClient, useApp } from "../store";
import { ModelOptions } from "./ModelDefaults";

const NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/;
const HOME = "~";
const message = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** The New session tab of Sessions: a name, a folder on the service's machine, a tool and its model. */
export function NewSession({ onClose }: { onClose(): void }) {
  const client = useActiveClient();
  const act = useApp((s) => s.act);
  const maxActive = useApp((s) => s.history.maxActive);
  const atLimit = useApp((s) => activeCount(s.sessions) >= s.history.maxActive);
  const { settings, loading: settingsLoading, loadError } = useStartSettings(client);
  const [name, setName] = useState("");
  const [tools, setTools] = useState<StartTool[] | null>(null);
  const [toolsError, setToolsError] = useState("");
  const [pickedTool, setPickedTool] = useState("");
  const [pickedModels, setPickedModels] = useState<Record<string, string>>({});
  const [path, setPath] = useState("");
  const [hidden, setHidden] = useState(false);
  const [listing, setListing] = useState<DirListing | null>(null);
  const [listed, setListed] = useState(false);
  const [dirError, setDirError] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  // Answers can arrive out of order: only the newest request may change the form.
  const latest = useRef(0);

  function browse(to: string, showHidden = hidden) {
    const request = ++latest.current;
    setPath(to === HOME ? "" : to);
    setListed(false);
    setDirError("");
    if (!to.trim()) {
      setDirError("Enter a folder.");
      return;
    }
    client.dirs(to.trim(), showHidden).then(
      (found) => {
        if (request !== latest.current) return;
        setListing(found);
        setListed(true);
        if (to === HOME) setPath(found.path);
      },
      (err: unknown) => {
        if (request !== latest.current) return;
        setListing(null);
        setDirError(message(err));
      },
    );
  }

  useEffect(() => {
    let live = true;
    client.startModels().then(
      (found) => live && setTools(found.filter((t) => t.installed)),
      (err: unknown) => live && setToolsError(message(err)),
    );
    browse(HOME);
    return () => {
      live = false;
      latest.current++;
    };
  }, [client]);

  const tool = tools?.find((t) => t.name === pickedTool) ?? tools?.[0];
  const saved = tool && settings?.default_models[tool.name];
  const defaultModel = saved && tool.models.some((m) => m.id === saved) ? saved : "";
  const model = (tool && pickedModels[tool.name]) ?? defaultModel;
  const loadingTools = !toolsError && (!tools || settingsLoading || (!settings && !loadError));
  const wanted = name.trim();
  const badName = !!wanted && !NAME_PATTERN.test(wanted);
  const ready = !!wanted && !badName && !!tool && !loadingTools && listed && !busy && !atLimit;

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready || !listing) return;
    setBusy(true);
    setError("");
    const owner = ownerOf(useApp.getState(), "sessions");
    const created = await act((c) =>
      c.start("default", { tool: tool.name, name: wanted, work_dir: listing.path, model: model || null }).catch((err: unknown) => {
        if (err instanceof ApiError && err.status === 401) throw err;
        setError(message(err));
        return undefined;
      }),
    );
    setBusy(false);
    if (!created) return;
    const app = useApp.getState();
    app.openTabIn(owner, { kind: "session", sessionId: created.id }, "left", "tab");
    app.closeTabsIn(owner, (content) => content.kind === "new-session");
  }

  return (
    <section className="view new-session" aria-label="New session">
      <form onSubmit={(event) => void submit(event)} aria-busy={busy}>
        <h2>New session</h2>
        <label className="field">
          Name
          <input autoFocus value={name} disabled={busy} maxLength={32} autoComplete="off" spellCheck={false} aria-invalid={badName || undefined} aria-describedby="new-session-name-hint" onChange={(e) => setName(e.target.value)} />
        </label>
        <p id="new-session-name-hint" className={badName ? "form-error" : "field-hint"}>Letters, digits, '-' and '_', starting with a letter or digit.</p>

        <label className="field">
          Working directory
          <input value={path} disabled={busy} placeholder="Loading…" autoComplete="off" spellCheck={false} aria-invalid={!!dirError || undefined} onChange={(e) => browse(e.target.value)} />
        </label>
        {dirError && <p className="form-error" role="alert">{dirError}</p>}
        <ul className="dir-list" aria-label="Folders">
          {listing?.parent && <li><button type="button" disabled={busy} aria-label="Parent folder" onClick={() => browse(listing.parent!)}>..</button></li>}
          {listing?.dirs.map((dir) => (
            <li key={dir}><button type="button" disabled={busy} onClick={() => browse(`${listing.path.replace(/\/$/, "")}/${dir}`)}>{dir}</button></li>
          ))}
        </ul>
        <div className="dir-tools">
          <button type="button" disabled={busy} onClick={() => browse(HOME)}>Home</button>
          <label>
            <input type="checkbox" checked={hidden} disabled={busy} onChange={(e) => { setHidden(e.target.checked); browse(path || HOME, e.target.checked); }} />
            Show hidden folders
          </label>
        </div>

        <label className="field">
          Harness
          <select value={tool?.name ?? ""} disabled={busy || !tool} onChange={(e) => setPickedTool(e.target.value)}>
            {!tool && <option value="">{loadingTools ? "Loading…" : "None"}</option>}
            {tools?.map((t) => <option key={t.name} value={t.name}>{t.name}</option>)}
          </select>
        </label>
        <label className="field">
          Model
          <select value={loadingTools ? "" : model} disabled={busy || !tool || loadingTools} onChange={(e) => setPickedModels({ ...pickedModels, [tool!.name]: e.target.value })}>
            <option value="">{loadingTools ? "Loading…" : "CLI default"}</option>
            {tool && !loadingTools && <ModelOptions models={tool.models} value={model || null} />}
          </select>
        </label>
        {tools?.length === 0 && <p className="form-error" role="alert">No agent CLI is installed on this service.</p>}
        {toolsError && <p className="form-error" role="alert">Couldn't load the harnesses: {toolsError}</p>}
        {loadError && <p className="form-error" role="alert">Couldn't load the default models: {loadError}</p>}
        {error && <p className="form-error" role="alert">{error}</p>}
        {atLimit && <p className="form-error" role="status">{maxActive} sessions are active, the most allowed. Close one to start another.</p>}
        <div className="dialog-actions">
          <button type="button" onClick={onClose}>Cancel</button>
          <button type="submit" className="primary" disabled={!ready}>{busy ? "Starting…" : "Start session"}</button>
        </div>
      </form>
    </section>
  );
}
