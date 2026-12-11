import { act } from "react";

/** The Select trigger inside `root` with this accessible name (aria-label, or the text of its label). */
export function combo(root: ParentNode, name: string): HTMLButtonElement {
  const found = [...root.querySelectorAll<HTMLButtonElement>('[role="combobox"]')].find((trigger) => {
    const labelled = trigger.getAttribute("aria-labelledby");
    const text = trigger.getAttribute("aria-label") ?? (labelled ? document.getElementById(labelled)?.textContent : "");
    return text?.trim() === name || (!trigger.hasAttribute("aria-label") && text?.trim().startsWith(name));
  });
  if (!found) throw new Error(`No combobox named ${name}`);
  return found;
}

const list = (trigger: HTMLElement) => document.getElementById(trigger.getAttribute("aria-controls") ?? "");

/** Open a Select, read its options as "value=label", and close it again without choosing. */
export async function optionsOf(trigger: HTMLButtonElement): Promise<string[]> {
  await act(async () => trigger.click());
  const rows = [...(list(trigger)?.querySelectorAll<HTMLElement>('[role="option"]') ?? [])].map((o) => `${o.dataset.value}=${o.textContent}`);
  await act(async () => void trigger.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true })));
  return rows;
}

/** Open a Select, click the option with this value, and check that it closed. */
export async function choose(trigger: HTMLButtonElement, value: string) {
  await act(async () => trigger.click());
  const option = [...(list(trigger)?.querySelectorAll<HTMLElement>('[role="option"]') ?? [])].find((o) => o.dataset.value === value);
  if (!option) throw new Error(`No option ${JSON.stringify(value)}`);
  await act(async () => option.click());
  if (trigger.getAttribute("aria-expanded") !== "false") throw new Error("The list did not close");
}

export const valueOf = (trigger: HTMLElement) => trigger.dataset.value;
