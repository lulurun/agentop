import { readCanvas, type ThemeCanvas } from "./canvas";
import { fnv1a64 } from "./default";
import { readEffects, type ThemeEffects } from "./effects";
import { readPanels, type ThemePanels } from "./panels";
import { object, parseJson, readHooks, readTokens, roles, validId, type FontRole, type Overrides } from "./grammar";

const mib = 1024 * 1024;
export const maxPackageBytes = 6 * mib;
const weights = { ui: [400, 500, 600], code: [400, 700] };
const mimePrefix = /^data:image\/(png|jpeg|webp);base64,/;
const base64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$(?![\s\S])/;

type Face = { role: FontRole; weight: number; bytes: Uint8Array<ArrayBuffer> };
type Image = { url: string; bytes: Uint8Array<ArrayBuffer>; type: string };
export type ThemePackage = Overrides & {
  id: string; rev: string; name: string; fonts: Face[]; image?: Image; warnings: string[]; effects?: ThemeEffects;
  canvas?: ThemeCanvas; panels?: ThemePanels;
};

function decode(input: unknown, what: string): Uint8Array<ArrayBuffer> {
  const refusal = `${what} is not valid base64 or is larger than 1 MiB.`;
  if (typeof input !== "string" || !input.length || input.length > 4 * Math.ceil(mib / 3) || !base64.test(input)) throw new Error(refusal);
  const decoded = atob(input);
  if (decoded.length > mib || btoa(decoded) !== input) throw new Error(refusal);
  return Uint8Array.from(decoded, (character) => character.charCodeAt(0));
}

function magic(bytes: Uint8Array, offset: number, tag: string): boolean {
  return [...tag].every((character, index) => bytes[offset + index] === character.charCodeAt(0));
}

function dimensions(bytes: Uint8Array, type: string): [number, number] {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (type === "png" && magic(bytes, 0, "\x89PNG\r\n\x1a\n") && magic(bytes, 12, "IHDR") &&
      bytes.length >= 33 && view.getUint32(8) === 13) return [view.getUint32(16), view.getUint32(20)];
  if (type === "jpeg" && magic(bytes, 0, "\xff\xd8")) {
    for (let pos = 2; pos + 4 < bytes.length;) {
      if (bytes[pos++] !== 0xff) break;
      while (bytes[pos] === 0xff) pos++;
      const marker = bytes[pos++];
      if (marker === 0xda || marker === 0xd9 || pos + 2 > bytes.length) break;
      const size = view.getUint16(pos);
      if (size < 2 || pos + size > bytes.length) break;
      if (size >= 8 && marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
        return [view.getUint16(pos + 5), view.getUint16(pos + 3)];
      }
      pos += size;
    }
  }
  if (type === "webp" && bytes.length >= 25 && magic(bytes, 0, "RIFF") && magic(bytes, 8, "WEBP")) {
    const chunk = view.getUint32(16, true);
    if (chunk <= bytes.length - 20) {
      const uint24 = (at: number) => bytes[at] + bytes[at + 1] * 256 + bytes[at + 2] * 65536;
      if (chunk >= 10 && magic(bytes, 12, "VP8X")) return [1 + uint24(24), 1 + uint24(27)];
      if (chunk >= 5 && magic(bytes, 12, "VP8L") && bytes[20] === 0x2f) {
        const packed = view.getUint32(21, true);
        return [1 + (packed & 0x3fff), 1 + ((packed >>> 14) & 0x3fff)];
      }
      if (chunk >= 10 && magic(bytes, 12, "VP8 ") && magic(bytes, 23, "\x9d\x01\x2a")) {
        return [view.getUint16(26, true) & 0x3fff, view.getUint16(28, true) & 0x3fff];
      }
    }
  }
  throw new Error(`Theme image data is not a valid ${type.toUpperCase()} file.`);
}

function readImage(value: unknown): Image | undefined {
  const raw = object(value);
  const slot = Object.keys(raw).find((key) => key !== "backdrop");
  if (slot !== undefined) throw new Error(`Unknown theme image slot: ${slot}. Only "backdrop" exists.`);
  if (!Object.hasOwn(raw, "backdrop")) return;
  const url = raw.backdrop;
  const prefix = typeof url === "string" ? mimePrefix.exec(url) : null;
  if (!prefix || typeof url !== "string") throw new Error("Theme image must be an embedded PNG, JPEG or WebP data: URL. Other URLs are never loaded.");
  const bytes = decode(url.slice(prefix[0].length), "Theme image");
  const [width, height] = dimensions(bytes, prefix[1]);
  if (width < 1 || height < 1 || width > 4096 || height > 4096 || width * height > 8_000_000) {
    throw new Error(`Theme image is ${width}x${height}. The limit is 4096 pixels per side and 8 megapixels.`);
  }
  return { url, bytes, type: `image/${prefix[1]}` };
}

function readFaces(value: unknown): Face[] {
  const raw = object(value);
  const unknownRole = Object.keys(raw).find((role) => !roles.includes(role as FontRole));
  if (unknownRole !== undefined) throw new Error(`Unknown theme font role: ${unknownRole}. Use "ui" or "code".`);
  return roles.flatMap((role) => {
    if (!Object.hasOwn(raw, role)) return [];
    const entries = raw[role];
    if (!Array.isArray(entries) || entries.length > weights[role].length) {
      throw new Error(`Theme font list "${role}" must hold at most ${weights[role].length} faces, one per weight.`);
    }
    const seen = new Set<number>();
    const faces = entries.map((entry: unknown) => {
      const { weight, data, ...rest } = object(entry);
      if (typeof weight === "number" && weights[role].includes(weight) && seen.has(weight)) {
        throw new Error(`Duplicate theme font face: ${role} ${weight}.`);
      }
      if (Object.keys(rest).length || typeof weight !== "number" || !weights[role].includes(weight)) {
        throw new Error(`Invalid theme font face in "${role}": allowed weights are ${weights[role].join(", ")}, with only "weight" and "data" fields.`);
      }
      seen.add(weight);
      const bytes = decode(data, `Theme font ${role} ${weight}`);
      if (!magic(bytes, 0, "wOF2")) throw new Error(`Theme font ${role} ${weight} must be WOFF2.`);
      return { role, weight, bytes };
    });
    if (faces.length && !seen.has(400)) throw new Error(`Theme font list "${role}" requires a 400 weight.`);
    return faces;
  });
}

export async function readThemeFile(file: File): Promise<Uint8Array<ArrayBuffer>> {
  if (file.size > maxPackageBytes) throw new Error("Theme package exceeds 6 MiB.");
  return new Uint8Array(await file.arrayBuffer());
}

export function parseTheme(bytes: Uint8Array<ArrayBuffer>): ThemePackage {
  if (bytes.byteLength > maxPackageBytes) throw new Error("Theme package exceeds 6 MiB.");
  const sourceKeys = new WeakMap<object, Set<string>>();
  const { format, schema, id, name, shared = {}, dark = {}, light = {}, fonts = {}, images = {}, ...extra } =
    object(parseJson(new TextDecoder("utf-8", { fatal: true }).decode(bytes), sourceKeys));
  if (format !== "agentop-theme") throw new Error("Unrecognized theme format.");
  if (schema !== 1 && schema !== 2 && schema !== 3 && schema !== 4 && schema !== 5) throw new Error("Theme package was made for a newer agentop.");
  const requiresCanvas = schema === 3 || schema === 4 || schema === 5;
  if (requiresCanvas && !Object.hasOwn(extra, "canvas")) throw new Error(`A schema-${schema} theme requires a canvas object.`);
  if (schema === 5 && !Object.hasOwn(extra, "panels")) throw new Error("A schema-5 theme requires a panels object.");
  if (!validId(id) || typeof name !== "string" || [...name].length < 1 || [...name].length > 64 || /[\p{Cc}\p{Cs}]/u.test(name)) {
    throw new Error("Invalid theme ID or name. The ID is 1 to 64 lowercase letters, digits or hyphens (not \"default\"); the name is 1 to 64 characters without control characters.");
  }
  const { hooks = {}, ...sharedTokens } = object(shared);
  if (Object.hasOwn(object(dark), "hooks") || Object.hasOwn(object(light), "hooks")) throw new Error("Theme hooks must be shared.");
  const nested = (key: string) => [sharedTokens, object(dark), object(light), object(hooks)].some((scope) => Object.hasOwn(scope, key));
  if (schema >= 2 && nested("effects")) {
    throw new Error("Theme effects must be in the top-level effects object.");
  }
  if (requiresCanvas && nested("canvas")) throw new Error("Theme canvas must be in the top-level canvas object.");
  if (schema === 5 && nested("panels")) throw new Error("Theme panels must be in the top-level panels object.");
  const { effects: rawEffects, canvas: rawCanvas, panels: rawPanels } = extra;
  const canvas = requiresCanvas ? readCanvas(rawCanvas, schema, sourceKeys) : undefined;
  const panels = schema === 5 ? readPanels(rawPanels, sourceKeys) : undefined;
  const warnings = Object.keys(extra)
    .filter((key) => !(key === "effects" && schema >= 2) && !(key === "canvas" && requiresCanvas) && !(key === "panels" && schema === 5))
    .map((key) => `Unknown theme field: ${key}`);
  const warn = (scope: string) => (key: string) => warnings.push(`Unknown theme value: ${scope}.${key}`);
  const faces = readFaces(fonts);
  const image = readImage(images);
  if (faces.reduce((sum, face) => sum + face.bytes.length, image?.bytes.length ?? 0) > 4 * mib) {
    throw new Error("Decoded theme assets exceed 4 MiB in total.");
  }
  const scopes = {
    shared: readTokens(sharedTokens, warn("shared")),
    dark: readTokens(dark, warn("dark")),
    light: readTokens(light, warn("light")),
    hooks: readHooks(hooks, warn("shared.hooks")),
  };
  const effects = schema === 2 || (requiresCanvas && Object.hasOwn(extra, "effects")) ? readEffects(rawEffects, scopes.hooks) : undefined;
  return {
    id, name, rev: fnv1a64(bytes), warnings, fonts: faces, image,
    ...scopes,
    ...(effects && { effects }),
    ...(canvas && { canvas }),
    ...(panels && { panels }),
  };
}
