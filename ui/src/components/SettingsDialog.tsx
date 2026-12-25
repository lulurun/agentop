import { useEffect, useState } from "react";
import type { ServiceInfo } from "../api/client";
import { keyHint } from "../hotkeys";
import { FONT_SIZES, PALETTE_KEYS, type Settings } from "../settings";
import { activeConnection, useActiveClient, useApp } from "../store";
import { connectionName } from "../connections";
import { openLayouts } from "../snapshots/state";
import { Dialog } from "./Dialog";
import { SelectField } from "./Select";
import { ThemeSettings } from "./ThemeSettings";

export function SettingsDialog() {
  const settings = useApp((s) => s.settings);
  const update = useApp((s) => s.updateSettings);
  const setDialog = useApp((s) => s.setDialog);
  const connection = useApp(activeConnection);
  const client = useActiveClient();
  const [service, setService] = useState<ServiceInfo | null>(null);

  useEffect(() => {
    let live = true;
    setService(null);
    client.service().then((info) => live && setService(info)).catch(() => undefined);
    return () => {
      live = false;
    };
  }, [client]);

  return (
    <Dialog title="Settings">
      <SelectField
        className="settings-field"
        label="Appearance"
        value={settings.theme}
        options={[
          { value: "system", label: "Same as this device" },
          { value: "light", label: "Light" },
          { value: "dark", label: "Dark" },
        ]}
        onChange={(v) => update({ theme: v as Settings["theme"] })}
      />
      <ThemeSettings />
      <label className="settings-field">
        Terminal font size
        <input
          type="number"
          min={FONT_SIZES.min}
          max={FONT_SIZES.max}
          value={settings.fontSize}
          onChange={(event) => {
            const fontSize = Number(event.target.value);
            if (fontSize >= FONT_SIZES.min && fontSize <= FONT_SIZES.max) update({ fontSize });
          }}
        />
      </label>
      <SelectField
        className="settings-field"
        label="Terminal drawing"
        value={settings.renderer}
        options={[
          { value: "auto", label: "Fast, using the graphics card" },
          { value: "dom", label: "Compatible" },
        ]}
        onChange={(v) => update({ renderer: v as Settings["renderer"] })}
      />
      <SelectField
        className="settings-field"
        label="Command palette key"
        value={settings.paletteKey}
        options={PALETTE_KEYS.map((key) => ({ value: key, label: key === "none" ? "None, its button only" : keyHint(key.slice(3)) }))}
        onChange={(v) => update({ paletteKey: v as Settings["paletteKey"] })}
      />
      <div className="settings-field">
        Saved layouts
        <button type="button" onClick={() => openLayouts()}>Open…</button>
      </div>
      <dl className="settings-version">
        <div><dt>This app</dt><dd>{__UI_VERSION__}</dd></div>
        {service && (
          <div>
            <dt>{connectionName(connection, service.name)}</dt>
            <dd>
              {service.commit ? `${service.ref ?? service.version} (${service.commit})` : service.version}
              {service.checkout_commit && service.commit && service.checkout_commit !== service.commit && `, ${service.checkout_commit} after a restart`}
            </dd>
          </div>
        )}
      </dl>
      <div className="dialog-actions">
        <button type="button" onClick={() => setDialog(null)}>
          Close
        </button>
      </div>
    </Dialog>
  );
}
