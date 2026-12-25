/** Dialogues' entries in the command palette: the dialogues last listed, and what the shown one's buttons do. */
import { currentFeature, useApp } from "../../store";
import { isBusy } from "../../sessionActions";
import type { PaletteItem, PaletteProject, PaletteSource } from "../../palette/types";
import { dialogueKey, FEATURE, knownDialogues, openWizard, removeDialogue, removeWords, selectDialogue, stopDialogue, useDialogues } from "./state";

export const palette: PaletteSource = {
  subscribe: (changed) => useDialogues.subscribe(changed),
  items({ connection, current, linked, projects }) {
    const known = knownDialogues(connection);
    const to = (id: string) => ({ connection, feature: FEATURE, project: id, enter: () => selectDialogue(id, connection) });
    const items: (PaletteItem | PaletteProject)[] = known.map((d) => ({
      id: `dialogue/${d.id}`, projectName: d.id, kind: "Dialogue", name: d.title, state: d.running ? "running" : "finished",
      keywords: `${d.id} ${d.scenario} ${d.name_a} ${d.name_b}`, to: to(d.id),
    }));
    for (const id of projects) {
      if (!known.some((d) => d.id === id)) items.push({ id: `dialogue/${id}`, projectName: id, kind: "Dialogue", name: id, to: to(id) });
    }
    if (linked) items.push({ id: "new", kind: "Action", name: "New dialogue", keywords: "create", to: { connection, feature: FEATURE, enter: openWizard } });

    const app = useApp.getState();
    const shown = current && currentFeature(app) === FEATURE ? known.find((d) => d.id === app.scopes[connection]?.[FEATURE]) : undefined;
    if (shown) {
      const off = isBusy(dialogueKey(shown.id)) ? "Something is being done with this dialogue already." : undefined;
      if (shown.running) {
        // Its button asks nothing; here a wrong row is one key away, so this does.
        items.push({
          id: `stop/${shown.id}`, kind: "Action", name: `Stop dialogue ${shown.title}`, state: "asks first", off,
          ask: { text: `Stop the dialogue ${shown.title}? What was said so far is kept.`, yes: "Stop dialogue", no: "Cancel" }, act: () => stopDialogue(shown.id),
        });
      }
      items.push({
        id: `remove/${shown.id}`, kind: "Action", name: `Remove dialogue ${shown.title}`, state: "asks first", stamp: String(shown.running), off,
        ask: { text: removeWords(shown.running), yes: "Remove for good", no: "Keep" }, act: () => removeDialogue(shown.id),
      });
    }
    return items;
  },
};
