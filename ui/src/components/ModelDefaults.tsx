import { useEffect, useState } from "react";
import type { ServiceClient, StartModel, StartTool } from "../api/client";
import { useStartSettings } from "../startSettings";
import { SelectField, type SelectOption } from "./Select";

interface Catalogue {
  client: ServiceClient;
  tools?: StartTool[];
  error?: string;
}

/** Each installed CLI's default model on the connected service: what New session preselects. */
export function ModelDefaults({ client, host }: { client: ServiceClient; host: string }) {
  const { settings, loading, loadError, saveError, saving, reload, save } = useStartSettings(client);
  const [found, setFound] = useState<Catalogue>({ client });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let live = true;
    setFound({ client });
    client.startModels().then(
      (tools) => live && setFound({ client, tools }),
      (error: unknown) => live && setFound({ client, error: error instanceof Error ? error.message : String(error) }),
    );
    return () => {
      live = false;
    };
  }, [client, attempt]);

  // Another host's list must not show for even the render before the effect runs.
  const catalogue: Catalogue = found.client === client ? found : { client };
  const installed = catalogue.tools?.filter((t) => t.installed);
  const error = catalogue.error ?? loadError;

  function retry() {
    setAttempt(attempt + 1);
    reload();
  }

  let body;
  if (error) {
    body = (
      <>
        <p className="defaults-error" role="alert">Couldn't load default models: {error}</p>
        <button type="button" onClick={retry}>Retry</button>
      </>
    );
  } else if (!installed || !settings || loading) {
    body = <p className="field-hint" role="status">Loading models…</p>;
  } else if (!installed.length) {
    body = <p className="field-hint">No agent CLI is installed on this service.</p>;
  } else {
    body = installed.map((t) => {
      const value = settings.default_models[t.name] ?? null;
      const unavailable = !!value && !t.models.some((m) => m.id === value);
      return (
        <div key={t.name}>
          <SelectField
            className="settings-field"
            label={t.name}
            aria-label={`${t.name} default model`}
            value={value ?? ""}
            options={[{ value: "", label: "CLI default" }, ...modelOptions(t.models, value, true)]}
            onChange={(v) => save({ default_models: { [t.name]: v || null } })}
          />
          {unavailable && <p className="settings-note">{value} is no longer offered: New session preselects the CLI default.</p>}
          {t.discovery?.status === "error" && <p className="settings-note">Couldn't list {t.name}'s models{t.discovery.error ? `: ${t.discovery.error}` : ""}.{t.models.length ? " Showing the last list." : ""}</p>}
          {t.discovery?.status !== "error" && !t.models.length && <p className="settings-note">{t.name} lists no models.</p>}
        </div>
      );
    });
  }

  return (
    <section className="status-section model-defaults" aria-label="Default models">
      <h3>Default models on {host}</h3>
      <p className="field-hint">Preselected on the New session page.</p>
      {body}
      {saving && <p className="settings-note" role="status">Saving…</p>}
      {saveError && <p className="defaults-error" role="alert">Couldn't save: {saveError}</p>}
    </section>
  );
}

export function modelOptions(models: StartModel[], value: string | null, ids = false): SelectOption[] {
  return [
    ...(value && !models.some((m) => m.id === value) ? [{ value, label: `${value} (unavailable)` }] : []),
    ...models.map((m) => ({ value: m.id, label: ids && m.label !== m.id ? `${m.label} (${m.id})` : m.label })),
  ];
}
