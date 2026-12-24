import { alphaColor, object, opaqueColor, type Scheme } from "./grammar";

export type Bloom =
  | { kind: "radial"; color: string; opacity: number; x: number; y: number; width: number; height: number; fade: number }
  | { kind: "linear"; color: string; opacity: number; angle: number; fade: number };
const outerGlassPanels = ["header", "left", "right"] as const;
export const glassPanels = [...outerGlassPanels, "tabs", "main", "dialog"] as const;
export type Glass = Partial<Record<typeof glassPanels[number], string>> & { blur?: number };
export type SchemeCanvas = { base: string; blooms: Bloom[]; glass?: Glass };
export type ThemeCanvas = Partial<Record<Scheme, SchemeCanvas>>;
export type RGB = readonly [number, number, number];
type SourceKeys = WeakMap<object, Set<string>>;

function fields(raw: Record<string, unknown>, path: string, allowed: readonly string[], sourceKeys?: SourceKeys, required: readonly string[] = []) {
  for (const key of sourceKeys?.get(raw) ?? Object.keys(raw)) {
    if (!allowed.includes(key)) throw new Error(`Unknown theme canvas field: ${path}.${key}.`);
  }
  const missing = required.find((key) => !Object.hasOwn(raw, key));
  if (missing !== undefined) throw new Error(`Invalid theme canvas: ${path}.${missing} is required.`);
}

function color(value: unknown, path: string): string {
  const parsed = opaqueColor(value);
  if (!parsed) throw new Error(`Invalid theme canvas: ${path} must be an opaque #rrggbb colour.`);
  return parsed;
}

function integer(value: unknown, path: string, min: number, max: number): number {
  if (typeof value !== "number" || !Number.isInteger(value) || value < min || value > max) {
    throw new Error(`Invalid theme canvas: ${path} must be an integer from ${min} to ${max}.`);
  }
  return value;
}

function readBloom(value: unknown, path: string, sourceKeys?: SourceKeys): Bloom {
  const raw = object(value);
  if (!Object.hasOwn(raw, "kind")) throw new Error(`Invalid theme canvas: ${path}.kind is required.`);
  const { kind } = raw;
  if (kind !== "radial" && kind !== "linear") {
    throw new Error(`Invalid theme canvas: ${path}.kind must be "radial" or "linear".`);
  }
  const keys = ["kind", "color", "opacity", ...(kind === "radial" ? ["x", "y", "width", "height"] : ["angle"]), "fade"];
  fields(raw, path, keys, sourceKeys, keys);
  const base = { color: color(raw.color, `${path}.color`), opacity: integer(raw.opacity, `${path}.opacity`, 5, 100) };
  if (kind === "linear") {
    return { kind, ...base, angle: integer(raw.angle, `${path}.angle`, 0, 359), fade: integer(raw.fade, `${path}.fade`, 10, 100) };
  }
  return {
    kind, ...base,
    x: integer(raw.x, `${path}.x`, 0, 100), y: integer(raw.y, `${path}.y`, 0, 100),
    width: integer(raw.width, `${path}.width`, 10, 150), height: integer(raw.height, `${path}.height`, 10, 150),
    fade: integer(raw.fade, `${path}.fade`, 30, 100),
  };
}

function readGlass(value: unknown, path: string, schema: 3 | 4 | 5, sourceKeys?: SourceKeys): Glass {
  const raw = object(value);
  const allowed = schema === 3 ? outerGlassPanels : glassPanels;
  fields(raw, path, [...allowed, "blur"], sourceKeys);
  const panels = allowed.filter((panel) => Object.hasOwn(raw, panel));
  if (!panels.length) throw new Error(`Invalid theme canvas: ${path} must set at least one of ${allowed.join(", ")}.`);
  const glass: Glass = {};
  for (const panel of panels) {
    const fill = alphaColor(raw[panel]);
    if (!fill || (fill.length === 9 && parseInt(fill.slice(7), 16) < 0x66)) {
      throw new Error(`Invalid theme canvas: ${path}.${panel} must be #rrggbb or #rrggbbaa with alpha 66 to ff.`);
    }
    glass[panel] = fill;
  }
  if (Object.hasOwn(raw, "blur")) {
    const blur = integer(raw.blur, `${path}.blur`, 0, 24);
    if (blur) glass.blur = blur;
  }
  return glass;
}

function readScheme(value: unknown, path: string, schema: 3 | 4 | 5, sourceKeys?: SourceKeys): SchemeCanvas {
  const raw = object(value);
  fields(raw, path, ["base", "blooms", "glass"], sourceKeys, ["base"]);
  const base = color(raw.base, `${path}.base`);
  const blooms = Object.hasOwn(raw, "blooms") ? raw.blooms : [];
  if (!Array.isArray(blooms) || blooms.length > 4) {
    throw new Error(`Invalid theme canvas: ${path}.blooms must be a list of at most 4 blooms.`);
  }
  return {
    base, blooms: blooms.map((bloom, index) => readBloom(bloom, `${path}.blooms.${index}`, sourceKeys)),
    ...(Object.hasOwn(raw, "glass") && { glass: readGlass(raw.glass, `${path}.glass`, schema, sourceKeys) }),
  };
}

export function readCanvas(value: unknown, schema: 3 | 4 | 5, sourceKeys?: SourceKeys): ThemeCanvas {
  const raw = object(value);
  fields(raw, "canvas", ["dark", "light"], sourceKeys);
  const schemes = Object.keys(raw) as Scheme[];
  if (!schemes.length) throw new Error(`A schema-${schema} theme requires a canvas for at least one scheme.`);
  const canvas: ThemeCanvas = {};
  for (const scheme of schemes) canvas[scheme] = readScheme(raw[scheme], `canvas.${scheme}`, schema, sourceKeys);
  return canvas;
}

export function bloomAlpha(opacity: number): number {
  return Math.round(opacity * 255 / 100);
}

export function hexRgb(value: string): RGB {
  return [1, 3, 5].map((at) => parseInt(value.slice(at, at + 2), 16) / 255) as unknown as RGB;
}

export function canvasCorners(canvas: SchemeCanvas): RGB[] {
  let corners = [hexRgb(canvas.base)];
  for (const bloom of canvas.blooms) {
    const rgb = hexRgb(bloom.color);
    const alpha = bloomAlpha(bloom.opacity) / 255;
    // Each channel is affine in each coverage, so its extrema are at box corners.
    corners = corners.flatMap((corner) => [
      corner,
      corner.map((channel, index) => rgb[index] * alpha + channel * (1 - alpha)) as unknown as RGB,
    ]);
  }
  return corners;
}
