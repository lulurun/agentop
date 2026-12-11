import { fontAlias, hooks, type ThemeCache } from "./grammar";

const root = ":root:root:root";
export const schemeQuery = "(prefers-color-scheme: light)";

export function writeThemeStyle(theme?: ThemeCache, image?: string) {
  const doc = document.documentElement;
  for (const [name, { attribute }] of Object.entries(hooks)) {
    const attr = `data-hook-${attribute}`;
    const value = theme?.hooks[name as keyof typeof hooks];
    if (value === undefined) doc.removeAttribute(attr);
    else doc.setAttribute(attr, value);
  }
  doc.toggleAttribute("data-theme-image", !!image);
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
  const dark = declarations(theme.dark);
  const light = declarations(theme.light);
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
