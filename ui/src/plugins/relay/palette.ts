/** Relay's entries in the command palette: its projects, the Workers the overview knows of, and its two pages. */
import { useApp } from "../../store";
import type { PaletteItem, PaletteProject, PaletteSource } from "../../palette/types";
import { findWorker, openOverview, useOverview, type OpenWorker } from "./overview";
import { FEATURE, listing, openCreator } from "./state";

const words = (id: string) => id.replaceAll("_", " ").replaceAll("-", " ");

function workerItem(connection: string, project: string, worker: OpenWorker, title: string | undefined): PaletteItem {
  return {
    id: `worker/${project}/${worker.id}`,
    kind: "Relay Worker",
    name: worker.id,
    project,
    state: [worker.action, words(worker.state)].filter(Boolean).join(", "),
    keywords: title,
    stamp: String(worker.opened_at),
    // Whether it still runs, and what it left if not, is the service's to say.
    async find(signal) {
      const saved = useApp.getState().connections.find((c) => c.id === connection);
      if (!saved) return "This service is no longer in the app.";
      const content = await findWorker(saved, project, worker.id, signal);
      return typeof content === "string" ? content : { connection, feature: FEATURE, project, content };
    },
  };
}

export const palette: PaletteSource = {
  subscribe(changed) {
    const stops = [listing.subscribe(changed), useOverview.subscribe(changed)];
    return () => stops.forEach((stop) => stop());
  },
  items({ connection, sessions, current, linked, projects }) {
    const url = useApp.getState().connections.find((c) => c.id === connection)?.url;
    const seen = useOverview.getState().services[connection];
    const overview = seen?.url === url ? seen : undefined;
    const listed = listing.snapshot(connection) ?? [];
    const names = new Set([...listed.map((p) => p.name), ...(overview?.projects ?? []), ...projects]);
    // The page's last answer says a service is away before anything else here does.
    const away = !linked && overview && ["offline", "signed-out", "off"].includes(overview.state)
      ? "Relay on this service could not be asked when it was last looked at." : undefined;
    const items: (PaletteItem | PaletteProject)[] = [];
    const running = new Set(Object.values(sessions).map((s) => `${s.project}/${s.display_name}`));
    for (const name of names) {
      const body = overview?.bodies[name];
      const loaded = body?.loaded ? body : undefined;
      items.push({
        id: `project/${name}`, projectName: name, kind: "Relay project", name, state: loaded && words(loaded.run_state), off: away,
        keywords: loaded?.plan?.direction, to: { connection, feature: FEATURE, project: name },
      });
      for (const worker of loaded?.workers ?? []) {
        // One with a session is listed as that session.
        if (running.has(`${name}/${worker.id}`)) continue;
        items.push({ ...workerItem(connection, name, worker, loaded!.actions.find((a) => a.id === worker.action)?.title), off: away });
      }
    }
    if (linked) items.push({ id: "new", kind: "Action", name: "New Relay project", keywords: "create make", to: { connection, feature: FEATURE, enter: openCreator } });
    if (current && linked) {
      items.push({ id: "overview", kind: "Page", name: "Relay overview", keywords: "all services projects workers needs you", to: { connection, feature: FEATURE, enter: openOverview } });
    }
    return items;
  },
};
