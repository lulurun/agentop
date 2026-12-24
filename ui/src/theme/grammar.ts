import { defaultThemeFingerprint, fnv1a64 } from "./default";

export const contractVersion = 2;
export function themeCacheBase(): string {
  return fnv1a64(new TextEncoder().encode(`${defaultThemeFingerprint()}:${contractVersion}`));
}
export const maxCacheBytes = 16 * 1024;
export const idPattern = /^[a-z0-9][a-z0-9-]{0,63}$(?![\s\S])/;
export const revisionPattern = /^[0-9a-f]{16}$(?![\s\S])/;
export const roles = ["ui", "code"] as const;
export type FontRole = typeof roles[number];
export type Scheme = "dark" | "light";

const opaque = /^#[0-9a-f]{6}$(?![\s\S])/;
const alpha = /^#[0-9a-f]{6}(?:[0-9a-f]{2})?$(?![\s\S])/;
const length = /^(?:0px|[1-9][0-9]?(?:\.[0-9]{1,2})?px|0\.[0-9]{1,2}px)$(?![\s\S])/;
const colorTokens = new Set((
  "ink surface raised line control-line text quiet action action-ink focus running starting failed exited " +
  "tool-claude tool-codex tool-antigravity syn-keyword syn-string syn-number syn-comment syn-title syn-type syn-attr syn-meta " +
  "term-bg term-fg term-cursor search-match search-match-ruler search-active search-active-ruler " +
  "highlight-bg highlight-fg highlight-active-bg highlight-active-fg"
).split(" "));
const alphaTokens = new Set(["term-selection", "backdrop", "scrim"]);
const radiusTokens = new Set(["radius-sm", "radius-md", "radius-lg", "radius-xl"]);
const shadowTokens = new Set(["shadow-popover", "shadow-menu", "shadow-dialog", "shadow-card"]);
export const hooks = {
  "selection-style": { attribute: "selection", values: ["edge", "fill", "outline"] },
  "tab-style": { attribute: "tab", values: ["flat", "underline", "pill"] },
  "panel-divider": { attribute: "divider", values: ["line", "gap", "none"] },
  "heading-case": { attribute: "heading", values: ["none", "uppercase", "small-caps"] },
  motion: { attribute: "motion", values: ["subtle", "none", "lively"] },
} as const;
export type Hook = keyof typeof hooks;
export type Hooks = Partial<Record<Hook, string>>;
export type Tokens = Record<string, string>;
export type Overrides = { shared: Tokens; dark: Tokens; light: Tokens; hooks: Hooks };
export type Identity = { id: string; rev: string; inst: number };
export type ThemeCache = Identity & Overrides & { v: 1; base: string; contract: typeof contractVersion; fonts: FontRole[] };

export function object(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) throw new Error("Expected an object.");
  return value as Record<string, unknown>;
}

export function validId(id: unknown): id is string {
  return typeof id === "string" && id !== "default" && idPattern.test(id);
}

export function opaqueColor(input: unknown): string | undefined {
  if (typeof input !== "string") return;
  const color = input.toLowerCase();
  if (opaque.test(color)) return color;
}

export function alphaColor(input: unknown): string | undefined {
  if (typeof input !== "string") return;
  const color = input.toLowerCase();
  if (alpha.test(color)) return color;
}

export function identity(value: Record<string, unknown>): Identity {
  const { id, rev, inst } = value;
  if (!validId(id) || typeof rev !== "string" || !revisionPattern.test(rev) ||
      typeof inst !== "number" || !Number.isSafeInteger(inst) || inst < 1) throw new Error("Invalid theme identity.");
  return { id, rev, inst };
}

export function themeKey({ id, rev, inst }: Identity): string {
  return `${id}@${rev}.${inst}`;
}

export function fontAlias(record: Identity, role: FontRole): string {
  return `agentop-theme-${record.id}-${record.rev}-${record.inst}-${role}`;
}

function within(value: string, min: number, max: number): boolean {
  if (!length.test(value)) return false;
  const number = Number(value.slice(0, -2));
  return number >= min && number <= max;
}

function shadow(value: string): string | undefined {
  if (value === "none") return value;
  const [x, y, blur, color, ...rest] = value.split(" ");
  if (rest.length || !x || !y || !blur || !color) return;
  if (!within(x.replace(/^-/, ""), 0, 24) || !within(y.replace(/^-/, ""), 0, 24) ||
      !within(blur, 0, 48) || !alpha.test(color.toLowerCase())) return;
  return `${x} ${y} ${blur} ${color.toLowerCase()}`;
}

const lengths: Readonly<Record<string, readonly [number, number]>> = {
  "font-size-base": [13, 15], "radius-pill": [0, 24], "border-width": [1, 2], "edge-width": [2, 6],
};

function token(name: string, input: unknown): string | undefined | null {
  const value = typeof input === "string" ? input : "";
  if (colorTokens.has(name) || /^ansi-(?:[0-9]|1[0-5])$(?![\s\S])/.test(name)) return opaqueColor(value);
  if (alphaTokens.has(name)) return alphaColor(value);
  if (shadowTokens.has(name)) return shadow(value);
  if (radiusTokens.has(name)) return within(value, 0, 16) ? value : undefined;
  if (name === "weight-strong") return value === "500" || value === "600" ? value : undefined;
  if (name === "radius-pill" && value === "999px") return value;
  if (Object.hasOwn(lengths, name)) return within(value, ...lengths[name]) ? value : undefined;
  return null;
}

export function readTokens(value: unknown, unknown: (name: string) => void): Tokens {
  const result: Tokens = {};
  for (const [name, input] of Object.entries(object(value))) {
    const parsed = token(name, input);
    if (parsed === null) unknown(name);
    else if (parsed === undefined) throw new Error(`Invalid theme token: ${name}.`);
    else result[name] = parsed;
  }
  return result;
}

export function readHooks(value: unknown, unknown: (name: string) => void): Hooks {
  const result: Hooks = {};
  for (const [name, input] of Object.entries(object(value))) {
    const key = name as Hook;
    if (!Object.hasOwn(hooks, key)) unknown(name);
    else if (typeof input !== "string" || !(hooks[key].values as readonly string[]).includes(input)) {
      throw new Error(`Invalid theme hook: ${name}.`);
    } else result[key] = input;
  }
  return result;
}

function recordSourceKeys(value: unknown, orders: Set<string>[], sourceKeys: WeakMap<object, Set<string>>) {
  let next = 0;
  const pending: object[] = [];
  const push = (child: unknown) => {
    if (child && typeof child === "object") pending.push(child);
  };
  push(value);
  while (pending.length) {
    const current = pending.pop()!;
    if (Array.isArray(current)) {
      for (let i = current.length - 1; i >= 0; i--) push(current[i]);
    } else {
      const keys = orders[next++];
      sourceKeys.set(current, keys);
      for (const key of [...keys].reverse()) push((current as Record<string, unknown>)[key]);
    }
  }
}

// JSON.parse validates syntax. Scan the original string for duplicate decoded keys,
// including escaped spellings, without recursing into package-controlled nesting.
export function parseJson(text: string, sourceKeys?: WeakMap<object, Set<string>>): unknown {
  const value: unknown = JSON.parse(text);
  // Object.keys reorders integer keys, including keys spelled with escapes.
  const orders: Set<string>[] | undefined = sourceKeys && /"[\d\\]/.test(text) ? [] : undefined;
  const scopes: (Set<string> | null)[] = [];
  const lexeme = /"(?:[^"\\]|\\[\s\S])*"|[{}\[\]]/g;
  const colon = /[ \n\t\r]*:/y;
  for (const match of text.matchAll(lexeme)) {
    const word = match[0];
    if (word === "{") {
      const keys = new Set<string>();
      scopes.push(keys);
      orders?.push(keys);
    } else if (word === "[") scopes.push(null);
    else if (word === "}" || word === "]") scopes.pop();
    else {
      const keys = scopes.at(-1);
      colon.lastIndex = match.index + word.length;
      if (!keys || !colon.test(text)) continue;
      const key: string = JSON.parse(word);
      if (keys.has(key)) throw new Error(`Duplicate JSON key: "${key}".`);
      keys.add(key);
    }
  }
  if (orders && sourceKeys) recordSourceKeys(value, orders, sourceKeys);
  return value;
}

export function readCache(text: string, base: string, key: string): ThemeCache {
  if (text.length > maxCacheBytes || new TextEncoder().encode(text).length > maxCacheBytes) throw new Error("Theme cache is too large.");
  const raw = object(parseJson(text));
  const record = identity(raw);
  const fields = ["v", "id", "rev", "inst", "base", "contract", "shared", "dark", "light", "hooks", "fonts"];
  if (Object.keys(raw).some((name) => !fields.includes(name)) || raw.v !== 1 || raw.contract !== contractVersion ||
      !revisionPattern.test(base) || raw.base !== base || themeKey(record) !== key) throw new Error("Stale theme cache.");
  const { fonts } = raw;
  if (!Array.isArray(fonts) || fonts.some((role) => !roles.includes(role)) || new Set(fonts).size !== fonts.length) {
    throw new Error("Invalid font roles in theme cache.");
  }
  const rejectUnknown = () => { throw new Error("Unknown theme cache value."); };
  return {
    ...record, v: 1, base, contract: contractVersion, fonts,
    shared: readTokens(raw.shared, rejectUnknown),
    dark: readTokens(raw.dark, rejectUnknown),
    light: readTokens(raw.light, rejectUnknown),
    hooks: readHooks(raw.hooks, rejectUnknown),
  };
}
