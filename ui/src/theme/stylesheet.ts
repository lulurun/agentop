import { bloomAlpha, glassPanels, type Bloom, type SchemeCanvas, type ThemeCanvas } from "./canvas";
import { glowAlpha, type SchemeEffects, type ThemeEffects } from "./effects";
import { fontAlias, hooks, type ThemeCache } from "./grammar";
import type { PanelEdges, ThemePanels } from "./panels";

const root = ":root:root:root";
export const schemeQuery = "(prefers-color-scheme: light)";

function effectDeclarations(effects?: SchemeEffects) {
  let result = "";
  if (effects?.glow) result += `--theme-select-glow:inset 0 0 8px color-mix(in srgb,var(--focus) ${glowAlpha[effects.glow] * 100}%,transparent);`;
  if (effects?.tabAccent) {
    const [start, end] = effects.tabAccent;
    result += `--theme-tab-accent:linear-gradient(90deg in srgb,${start},${end});`;
    result += `--theme-tab-edge:linear-gradient(180deg in srgb,${start},${end});`;
    result += "--theme-tab-lane:5px;--theme-tab-label-overflow:clip;--theme-tab-close-overflow:hidden;";
  }
  return result;
}

function bloomImage(bloom: Bloom): string {
  const strength = bloomAlpha(bloom.opacity).toString(16).padStart(2, "0");
  const stops = `${bloom.color}${strength} 0%,${bloom.color}00 ${bloom.fade}%`;
  return bloom.kind === "radial"
    ? `radial-gradient(${bloom.width}% ${bloom.height}% at ${bloom.x}% ${bloom.y}%,${stops})`
    : `linear-gradient(${bloom.angle}deg,${stops})`;
}

export function canvasDeclarations(canvas?: SchemeCanvas): string {
  if (!canvas) return "";
  const image = canvas.blooms.length ? [...canvas.blooms].reverse().map(bloomImage).join(",") : "none";
  let result = `--theme-canvas-base:${canvas.base};--theme-canvas-image:${image};--theme-canvas-clear:transparent;`;
  for (const panel of glassPanels) {
    const fill = canvas.glass?.[panel];
    if (fill) result += `--theme-glass-${panel}:${fill};`;
  }
  if (canvas.glass?.tabs || canvas.glass?.main) {
    result += "--theme-workbench-clear:transparent;--theme-pane-base:var(--term-bg);";
  }
  if (canvas.glass?.main) result += "--theme-memory-clear:transparent;--theme-memory-busy-opacity:1;";
  if (canvas.glass?.dialog) {
    result += `--theme-dialog-base:${canvas.base};--theme-dialog-image:linear-gradient(var(--theme-glass-dialog),var(--theme-glass-dialog)),${image};`;
  }
  if (canvas.glass?.blur) result += `--theme-glass-blur:blur(${canvas.glass.blur}px);`;
  return result;
}

export function panelDeclarations(panels?: ThemePanels): string {
  if (!panels) return "";
  return `--theme-panel-margin-set:${panels.margin}px;--theme-panel-gap-set:${panels.gap}px;--theme-panel-radius-set:${panels.radius}px;`;
}

export function edgeDeclarations(edges?: PanelEdges): string {
  return (edges?.rim ? `--theme-panel-rim:${edges.rim};` : "") + (edges?.shadow ? `--theme-panel-shadow:${edges.shadow};` : "");
}

export function writeThemeStyle(theme?: ThemeCache, image?: string, effects?: ThemeEffects, canvas?: ThemeCanvas, panels?: ThemePanels) {
  const doc = document.documentElement;
  for (const [name, { attribute }] of Object.entries(hooks)) {
    const attr = `data-hook-${attribute}`;
    const value = theme?.hooks[name as keyof typeof hooks];
    if (value === undefined) doc.removeAttribute(attr);
    else doc.setAttribute(attr, value);
  }
  doc.toggleAttribute("data-theme-image", !!image);
  doc.toggleAttribute("data-theme-effects", !!effects);
  doc.toggleAttribute("data-theme-canvas", !!canvas);
  doc.toggleAttribute("data-theme-panels", !!panels);
  doc.toggleAttribute("data-theme-busy-pulse", effects?.pulse === "gentle");
  let style = document.getElementById("agentop-theme");
  if (!theme) {
    style?.remove();
    return;
  }
  const declarations = (values: Record<string, string>) =>
    Object.entries(values).map(([name, value]) => `--${name}:${value};`).join("");
  const rule = (selector: string, values: string) => values ? `${selector}{${values}}` : "";
  let shared = declarations(theme.shared);
  for (const role of theme.fonts) shared += `--${role}:"${fontAlias(theme, role)}",var(--${role}-stack);`;
  if (image) shared += `--theme-backdrop-image:url("${image}");`;
  shared += panelDeclarations(panels);
  const dark = declarations(theme.dark) + effectDeclarations(effects?.dark) + canvasDeclarations(canvas?.dark) + edgeDeclarations(panels?.dark);
  const light = declarations(theme.light) + effectDeclarations(effects?.light) + canvasDeclarations(canvas?.light) + edgeDeclarations(panels?.light);
  const rules = [
    rule(root, shared),
    dark && `@media not all and ${schemeQuery}{${rule(root + ':not([data-theme="light"])', dark)}}`,
    rule(root + '[data-theme="dark"]', dark),
    light && `@media ${schemeQuery}{${rule(root + ':not([data-theme="dark"])', light)}}`,
    rule(root + '[data-theme="light"]', light),
  ];
  if (!style) {
    style = document.createElement("style");
    style.id = "agentop-theme";
    document.head.append(style);
  }
  style.textContent = rules.filter(Boolean).join("\n");
}

export function writeAppearance(appearance: string | null) {
  if (appearance === "light" || appearance === "dark") document.documentElement.dataset.theme = appearance;
  else delete document.documentElement.dataset.theme;
}

export function writeThemeColor(fallback: string) {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  if (meta) meta.content = getComputedStyle(document.documentElement).getPropertyValue("--ink").trim() || fallback;
}
