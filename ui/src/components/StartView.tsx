import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import type { StartModel, StartSettings, StartSettingsPatch, StartTool } from "../api/client";
import { useStart, type Pending } from "../start";
import { activeCount, useActiveClient, useApp } from "../store";
import { GearIcon } from "./icons";
import { ToolBadge } from "./Sidebar";
/** A touch screen types a new line on Enter, as the input bar does. */
const touchScreen = () => {
  try {
    return window.matchMedia("(pointer: coarse)").matches;
  } catch {
    return false;
  }
};

function basename(path: string): string {
  return path.replace(/\/+$/, "").split("/").pop() || path;
}

function SendIcon() {
  return (
    <svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">
      <path d="M2.5 8h10M8.5 4l4 4-4 4" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function useNow(active: boolean): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => setNow(Date.now()), 200);
    return () => clearInterval(timer);
  }, [active]);
  return now;
}

function quotaText(tool: StartTool | undefined): string {
  if (!tool?.quota) return "quota unknown";
  return tool.quota.map((w) => `${w.name} ${Math.round(w.used_percent)}%`).join(" · ");
}

/** Sessions' start buffer: a session from its first prompt (docs/0_04_start.md). */
export function StartView() {
  const client = useActiveClient();
  const { draft, pending, setDraft, send } = useStart();
  const [touch] = useState(touchScreen);
  const [tools, setTools] = useState<StartTool[]>([]);
  const [settings, setSettings] = useState<StartSettings | null>(null);
  const [settingsError, setSettingsError] = useState("");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const box = useRef<HTMLTextAreaElement>(null);
  const current = useRef(client);
  current.current = client;
  const atLimit = useApp((s) => activeCount(s.sessions) >= s.history.maxActive);

  useEffect(() => {
    let live = true;
    setTools([]);
    setSettings(null);
    setSettingsError("");
    client.startModels().then((rows) => live && setTools(rows), () => live && setTools([]));
    client.startSettings().then((row) => live && setSettings(row), (e: Error) => live && setSettingsError(e.message));
    return () => { live = false; };
  }, [client]);
  useEffect(() => {
    if (!touch) box.current?.focus({ preventScroll: true });
  }, [touch]);

  function submit() {
    const prompt = draft.trim();
    if (!prompt) return;
    setDraft("");
    send(client, prompt);
  }

  async function saveSettings(patch: StartSettingsPatch) {
    setSettingsError("");
    try {
      const saved = await client.saveStartSettings(patch);
      if (current.current === client) setSettings(saved);
    } catch (e) {
      if (current.current === client) setSettingsError(e instanceof Error ? e.message : String(e));
    }
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== "Enter" || event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.ctrlKey || event.metaKey || (!touch && !event.shiftKey && !event.altKey)) {
      event.preventDefault();
      submit();
    }
  }

  return (
    <div className="start-view">
      <div className="start-inner">
        <h2 className="start-title">Start a session</h2>
        <p className="start-lede">Say what the session should do. agentop picks the agent, model and folder, then hands your prompt over, less any words that only asked for the session.</p>
        <div className="composer start-composer">
          <textarea
            ref={box}
            rows={4}
            value={draft}
            placeholder="What should the new session do?"
            enterKeyHint={touch ? "enter" : "send"}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={onKeyDown}
          />
          <div className="composer-tools">
            <button type="button" className="start-gear" aria-pressed={settingsOpen} onClick={() => setSettingsOpen(!settingsOpen)} title="How agentop chooses">
              <GearIcon />
            </button>
            <span className="start-spacer" />
            {!touch && <span className="composer-hint">Shift+Enter for a new line</span>}
            <button type="button" className="input-send" data-empty={!draft.trim() || undefined} disabled={!draft.trim()} onClick={submit} title="Start a session with this prompt">
              <SendIcon />
            </button>
          </div>
        </div>
        {atLimit && <p className="start-note">All sessions are in use: starting one closes the Sessions session idle longest.</p>}
        {settingsOpen && <StartSettingsPanel tools={tools} settings={settings} error={settingsError} save={saveSettings} />}
        {pending.length > 0 && (
          <ol className="start-rows" aria-label="Starting">
            {pending.map((p) => (
              <PendingRow key={p.key} pending={p} tools={tools} defaults={settings?.default_models ?? {}} />
            ))}
          </ol>
        )}
      </div>
    </div>
  );
}

function modelLabel(tools: StartTool[], tool: string | null | undefined, model: string | null | undefined): string {
  if (!model) return "default model";
  return tools.find((t) => t.name === tool)?.models.find((m) => m.id === model)?.label ?? model;
}

function Chips({ tool, model, cwd, tools }: { tool: string | null | undefined; model: string | null | undefined; cwd: string | null | undefined; tools: StartTool[] }) {
  return (
    <span className="start-chips">
      {tool && <ToolBadge tool={tool} />}
      <span className="start-chip">{modelLabel(tools, tool, model)}</span>
      {cwd && <span className="start-chip" title={cwd}>{basename(cwd)}</span>}
    </span>
  );
}

type Defaults = StartSettings["default_models"];

function PendingRow({ pending: p, tools, defaults }: { pending: Pending; tools: StartTool[]; defaults: Defaults }) {
  const client = useActiveClient();
  const { edit, launch, dismiss } = useStart();
  const now = useNow(p.phase === "counting");
  const title = p.choice?.title || p.decision?.title || p.prompt.slice(0, 60);

  if (p.phase === "probing") {
    return (
      <li className="start-row" data-phase="probing">
        <div className="start-line">
          <span className="start-pulse" aria-hidden="true" />
          <span>Prompt received · working out where to run it…</span>
        </div>
        <p className="start-prompt">{p.prompt}</p>
      </li>
    );
  }
  if (p.phase === "failed" || !p.choice) {
    return (
      <li className="start-row" data-phase="failed">
        <div className="start-line">
          <span>Couldn't start: {p.error}</span>
          <button type="button" className="start-link" onClick={() => dismiss(p.key)}>Dismiss</button>
        </div>
        <p className="start-prompt">{p.prompt}</p>
      </li>
    );
  }
  const { choice, decision } = p;
  const seconds = p.deadline ? Math.max(0, Math.ceil((p.deadline - now) / 1000)) : 0;
  const editing = p.phase === "editing" || p.phase === "asking";
  return (
    <li className="start-row" data-phase={p.phase}>
      <div className="start-line">
        {p.phase === "launching" ? (
          <span>Launching <strong>{title}</strong>…</span>
        ) : p.phase === "counting" ? (
          <span>Launching <strong>{title}</strong> in {seconds}s</span>
        ) : p.phase === "asking" ? (
          <span>Which folder should <strong>{title}</strong> work in?</span>
        ) : (
          <span>Ready to launch <strong>{title}</strong></span>
        )}
      </div>
      {!editing && <Chips tool={choice.tool} model={choice.model} cwd={choice.cwd} tools={tools} />}
      {!editing && choice.prompt !== p.prompt && <FirstPrompt prompt={choice.prompt} />}
      {decision && (decision.why || decision.reason) && (
        <p className="start-why">
          {[decision.why, decision.reason].filter(Boolean).join(" — ")}
          {decision.error && <> · the probe failed ({decision.error}), so this is a guess</>}
        </p>
      )}
      {editing && <ChoiceEditor pending={p} tools={tools} defaults={defaults} />}
      {p.error && <p className="start-error" role="alert">{p.error}</p>}
      {p.phase !== "launching" && (
        <div className="start-actions">
          <button type="button" className="primary" disabled={!choice.tool || !choice.cwd} onClick={() => launch(client, p.key)}>
            {p.phase === "counting" ? "Launch now" : "Launch"}
          </button>
          {p.phase === "counting" && <button type="button" onClick={() => edit(p.key)}>Change</button>}
          <button type="button" onClick={() => dismiss(p.key)}>Cancel</button>
        </div>
      )}
    </li>
  );
}

function FirstPrompt({ prompt }: { prompt: string }) {
  if (!prompt) return <p className="start-prompt start-first">No first prompt: the session opens and waits for you.</p>;
  return (
    <p className="start-prompt start-first">
      <span className="start-first-label">First prompt</span> {prompt}
    </p>
  );
}

function ChoiceEditor({ pending: p, tools, defaults }: { pending: Pending; tools: StartTool[]; defaults: Defaults }) {
  const change = useStart((s) => s.change);
  const choice = p.choice!;
  const installed = tools.filter((t) => t.installed);
  const models = installed.find((t) => t.name === choice.tool)?.models ?? [];
  const unlisted = !!choice.model && !models.some((m) => m.id === choice.model);
  const candidates = p.decision?.candidates ?? [];
  const listId = `start-dirs-${p.key}`;
  return (
    <div className="start-editor">
      {p.phase === "asking" && candidates.length > 0 && (
        <div className="start-candidates">
          {candidates.map((dir) => (
            <button key={dir} type="button" aria-pressed={choice.cwd === dir} title={dir} onClick={() => change(p.key, "cwd", dir)}>
              {basename(dir)}
            </button>
          ))}
        </div>
      )}
      <label className="field">
        Folder
        <input value={choice.cwd} list={listId} spellCheck={false} placeholder="/path/to/folder" onChange={(e) => change(p.key, "cwd", e.target.value)} />
        <datalist id={listId}>
          {candidates.map((dir) => (
            <option key={dir} value={dir} />
          ))}
        </datalist>
      </label>
      <div className="start-editor-row">
        <label className="field">
          Agent
          <select value={choice.tool} onChange={(e) => change(p.key, "tool", e.target.value, defaultModel(tools, e.target.value, defaults))}>
            {!choice.tool && <option value="">Choose…</option>}
            {installed.map((t) => (
              <option key={t.name} value={t.name}>{t.name}</option>
            ))}
          </select>
        </label>
        <label className="field">
          Model
          <select value={choice.model ?? ""} onChange={(e) => change(p.key, "model", e.target.value || null)}>
            <option value="">CLI default</option>
            {unlisted && <option value={choice.model!}>{choice.model} (unavailable)</option>}
            {models.map((m) => (
              <option key={m.id} value={m.id}>{m.label} ({m.tier})</option>
            ))}
          </select>
        </label>
        <label className="field">
          Name
          <input value={choice.name} maxLength={32} spellCheck={false} onChange={(e) => change(p.key, "name", e.target.value)} />
        </label>
      </div>
      <label className="field">
        First prompt
        <textarea rows={3} value={choice.prompt} placeholder="None: the session opens and waits" onChange={(e) => change(p.key, "prompt", e.target.value)} />
      </label>
    </div>
  );
}

/** The owner's default for `tool`, if the catalogue still offers it. */
export function defaultModel(tools: StartTool[], tool: string, defaults: Defaults): string | null {
  const id = defaults[tool];
  return id && tools.find((t) => t.name === tool)?.models.some((m) => m.id === id) ? id : null;
}

function ModelOptions({ models, value }: { models: StartModel[]; value: string | null }) {
  return (
    <>
      {value && !models.some((m) => m.id === value) && <option value={value}>{value} (unavailable)</option>}
      {models.map((m) => (
        <option key={m.id} value={m.id}>{m.label}</option>
      ))}
    </>
  );
}

function StartSettingsPanel({ tools, settings, error, save }: { tools: StartTool[]; settings: StartSettings | null; error: string; save: (patch: StartSettingsPatch) => Promise<void> }) {
  const probeTools = useMemo(() => tools.filter((t) => t.installed && t.can_probe), [tools]);
  const installed = useMemo(() => tools.filter((t) => t.installed), [tools]);
  if (!settings) return error ? <p className="start-error" role="alert">{error}</p> : null;
  const probe = probeTools.find((t) => t.name === settings.probe_tool);
  const light = probe?.models.filter((m) => m.tier === "light") ?? [];
  const askLabel = probe?.models.find((m) => m.id === probe.ask_model)?.label ?? probe?.ask_model;
  return (
    <section className="start-settings" aria-label="How agentop chooses">
      <div className="start-editor-row">
        <label className="field">
          Probe CLI
          <select value={probe ? settings.probe_tool : ""} disabled={!probeTools.length} onChange={(e) => void save({ probe_tool: e.target.value, probe_model: null })}>
            {!probe && <option value="">{probeTools.length ? "Choose…" : "No installed CLI can probe"}</option>}
            {probeTools.map((t) => (
              <option key={t.name} value={t.name}>{t.name}</option>
            ))}
          </select>
        </label>
        <label className="field">
          Probe model
          <select value={probe ? (settings.probe_model ?? "") : ""} disabled={!probe} onChange={(e) => void save({ probe_model: e.target.value || null })}>
            <option value="">{askLabel ? `CLI default (${askLabel})` : "CLI default"}</option>
            {probe && <ModelOptions models={light} value={settings.probe_model} />}
          </select>
        </label>
        <label className="field">
          Close after idle (hours, 0 = never)
          <input type="number" min={0} step={1} defaultValue={settings.idle_hours} onBlur={(e) => void save({ idle_hours: Math.max(0, Number(e.target.value) || 0) })} />
        </label>
      </div>
      <div className="start-defaults">
        <span className="start-defaults-title">Default model, when the prompt names none</span>
        {installed.length === 0 && <p className="start-note">No agent CLI is installed.</p>}
        {installed.map((t) => {
          const value = settings.default_models[t.name] ?? null;
          return (
            <label key={t.name} className="start-default">
              <ToolBadge tool={t.name} />
              <select aria-label={`${t.name} default model`} value={value ?? ""} onChange={(e) => void save({ default_models: { [t.name]: e.target.value || null } })}>
                <option value="">CLI default</option>
                <ModelOptions models={t.models} value={value} />
              </select>
              <span className="start-quota">{quotaText(t)}</span>
            </label>
          );
        })}
      </div>
      {error && <p className="start-error" role="alert">{error}</p>}
    </section>
  );
}
