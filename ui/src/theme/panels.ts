import { alphaColor, object, type Scheme } from "./grammar";

export type PanelEdges = { rim?: string; shadow?: string };
export type ThemePanels = { margin: number; gap: number; radius: number } & Partial<Record<Scheme, PanelEdges>>;
type SourceKeys = WeakMap<object, Set<string>>;

const bounds = { margin: 24, gap: 32, radius: 24 } as const;

function fields(raw: Record<string, unknown>, path: string, allowed: readonly string[], sourceKeys?: SourceKeys) {
  for (const key of sourceKeys?.get(raw) ?? Object.keys(raw)) {
    if (!allowed.includes(key)) throw new Error(`Unknown theme panels field: ${path}.${key}.`);
  }
}

function readEdges(value: unknown, path: string, sourceKeys?: SourceKeys): PanelEdges {
  const raw = object(value);
  fields(raw, path, ["rim", "shadow"], sourceKeys);
  if (!Object.hasOwn(raw, "rim") && !Object.hasOwn(raw, "shadow")) {
    throw new Error(`Invalid theme panels: ${path} must set rim, shadow or both.`);
  }
  const edges: PanelEdges = {};
  if (Object.hasOwn(raw, "rim")) {
    const rim = alphaColor(raw.rim);
    if (!rim) throw new Error(`Invalid theme panels: ${path}.rim must be #rrggbb or #rrggbbaa.`);
    edges.rim = rim;
  }
  if (Object.hasOwn(raw, "shadow")) {
    const shadow = alphaColor(raw.shadow);
    if (!shadow || shadow.length !== 9 || parseInt(shadow.slice(7), 16) > 0x99) {
      throw new Error(`Invalid theme panels: ${path}.shadow must be #rrggbbaa with alpha 00 to 99.`);
    }
    edges.shadow = shadow;
  }
  return edges;
}

export function readPanels(value: unknown, sourceKeys?: SourceKeys): ThemePanels {
  const raw = object(value);
  fields(raw, "panels", ["margin", "gap", "radius", "dark", "light"], sourceKeys);
  const geometry = {} as Record<keyof typeof bounds, number>;
  for (const [key, max] of Object.entries(bounds) as [keyof typeof bounds, number][]) {
    if (!Object.hasOwn(raw, key)) throw new Error(`Invalid theme panels: panels.${key} is required.`);
    const number = raw[key];
    if (typeof number !== "number" || !Number.isInteger(number) || number < 0 || number > max) {
      throw new Error(`Invalid theme panels: panels.${key} must be an integer from 0 to ${max}.`);
    }
    geometry[key] = number;
  }
  const panels: ThemePanels = { ...geometry };
  for (const scheme of ["dark", "light"] as const) {
    if (Object.hasOwn(raw, scheme)) panels[scheme] = readEdges(raw[scheme], `panels.${scheme}`, sourceKeys);
  }
  return panels;
}
