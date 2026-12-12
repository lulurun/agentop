import { object, opaqueColor, type Hooks, type Scheme } from "./grammar";

export const glowAlpha = { soft: .16, bright: .24 } as const;

export type SchemeEffects = {
  glow?: keyof typeof glowAlpha;
  tabAccent?: readonly [string, string];
};

export type ThemeEffects = Partial<Record<Scheme, SchemeEffects>> & { pulse?: "gentle" };

function readScheme(value: unknown, scheme: Scheme, hooks: Hooks): SchemeEffects {
  const { glow, tabAccent, ...unknown } = object(value);
  for (const key of Object.keys(unknown)) throw new Error(`Unknown theme effect: ${scheme}.${key}.`);
  const result: SchemeEffects = {};
  if (glow !== undefined) {
    if (glow !== "soft" && glow !== "bright") throw new Error(`Invalid theme effect: ${scheme}.glow.`);
    result.glow = glow;
  }
  if (tabAccent !== undefined) {
    const start = Array.isArray(tabAccent) && opaqueColor(tabAccent[0]);
    const end = Array.isArray(tabAccent) && opaqueColor(tabAccent[1]);
    if (!Array.isArray(tabAccent) || tabAccent.length !== 2 || !start || !end) {
      throw new Error(`Invalid theme effect: ${scheme}.tabAccent requires two opaque hex colors.`);
    }
    if (hooks["tab-style"] !== "underline") throw new Error("Theme tabAccent requires shared tab-style: underline.");
    result.tabAccent = [start, end];
  }
  return result;
}

export function readEffects(value: unknown, hooks: Hooks): ThemeEffects {
  if (value === undefined) throw new Error("A schema-2 theme requires an effects object.");
  const { pulse, dark, light, ...unknown } = object(value);
  for (const key of Object.keys(unknown)) throw new Error(`Unknown theme effect: ${key}.`);
  if (pulse !== undefined && pulse !== "gentle") throw new Error("Invalid theme effect: pulse.");
  const result: ThemeEffects = {};
  if (pulse) result.pulse = pulse;
  for (const [scheme, scope] of [["dark", dark], ["light", light]] as const) {
    if (scope === undefined) continue;
    const parsed = readScheme(scope, scheme, hooks);
    if (parsed.glow || parsed.tabAccent) result[scheme] = parsed;
  }
  if (!result.pulse && !result.dark && !result.light) throw new Error("A schema-2 theme requires at least one effect.");
  return result;
}
