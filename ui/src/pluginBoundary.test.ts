import ts from "typescript";
import { describe, expect, it } from "vitest";

/** Only the registry's glob loads the Input plugin; other code goes by the plugin contract (plugins/types.ts). */
const PLUGIN = "src/plugins/input";
const REGISTRY = "src/plugins/registry.ts";
const REGISTRY_GLOB = "./*/index.tsx";
const STORAGE_KEY = "agentop.input.";

const sources = Object.fromEntries(
  Object.entries({
    ...import.meta.glob("./**/*.{ts,tsx}", { query: "?raw", import: "default", eager: true }),
    ...import.meta.glob("../e2e/**/*.ts", { query: "?raw", import: "default", eager: true }),
  }).map(([path, text]) => [new URL(path, "file:///src/x").pathname.slice(1), text as string]),
);

const resolve = (from: string, specifier: string) => new URL(specifier.replace(/[?#].*$/, ""), `file:///${from}`).pathname.slice(1);
const insidePlugin = (path: string) => path === PLUGIN || path.startsWith(`${PLUGIN}/`) || path.startsWith(`${PLUGIN}.`);

/** Whether a glob pattern could pick up a file of the plugin. */
function globReaches(from: string, pattern: string): boolean {
  const expression = resolve(from, pattern)
    .replace(/[.+^$()|[\]\\]/g, "\\$&")
    .replace(/\{([^}]*)\}/g, (_, list: string) => `(${list.split(",").join("|")})`)
    .replace(/\*\*\/|\*\*|\*/g, (star) => (star === "**/" ? "(.*/)?" : star === "**" ? ".*" : "[^/]*"));
  const match = new RegExp(`^${expression}$`);
  return ["index.tsx", "state.ts"].some((file) => match.test(`${PLUGIN}/${file}`));
}

function violations(path: string, text: string): string[] {
  if (insidePlugin(path)) return [];
  const found: string[] = [];
  const testCode = path.endsWith(".test.ts") || path.startsWith("e2e/");
  const check = (specifier: ts.Node | undefined) => {
    if (!specifier) return;
    if (!ts.isStringLiteralLike(specifier)) found.push(`computed import ${specifier.getText()}`);
    // A bare name is a package: there are no path aliases.
    else if (/^[./]/.test(specifier.text) && insidePlugin(resolve(path, specifier.text))) found.push(`imports ${specifier.text}`);
  };
  const visit = (node: ts.Node) => {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) check(node.moduleSpecifier);
    else if (ts.isExternalModuleReference(node)) check(node.expression);
    else if (ts.isImportTypeNode(node) && ts.isLiteralTypeNode(node.argument)) check(node.argument.literal);
    else if (ts.isCallExpression(node)) {
      const callee = node.expression.getText();
      if (node.expression.kind === ts.SyntaxKind.ImportKeyword || /^(require|vi\.(do)?(mock|unmock|importActual|importMock))$/.test(callee)) check(node.arguments[0]);
      else if (callee === "import.meta.glob") {
        const argument = node.arguments[0];
        const patterns = argument && ts.isArrayLiteralExpression(argument) ? [...argument.elements] : [argument];
        for (const pattern of patterns) {
          if (!pattern || !ts.isStringLiteralLike(pattern)) found.push("computed glob");
          else if (path === REGISTRY && pattern.text === REGISTRY_GLOB) continue;
          else if (!pattern.text.startsWith("!") && globReaches(path, pattern.text) && !testsReadingText(path, node)) found.push(`globs ${pattern.text}`);
        }
      }
    } else if (!testCode && (ts.isStringLiteralLike(node) || ts.isTemplateHead(node)) && node.text.startsWith(STORAGE_KEY)) {
      found.push(`names the plugin's storage key ${node.text}`);
    }
    ts.forEachChild(node, visit);
  };
  visit(ts.createSourceFile(path, text, ts.ScriptTarget.Latest, true, path.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS));
  return found;
}

/** A test may read every source as text, which loads no module. */
function testsReadingText(path: string, call: ts.CallExpression): boolean {
  return path.endsWith(".test.ts") && /query:\s*"\?raw"/.test(call.arguments[1]?.getText() ?? "");
}

describe("the Input plugin's boundary", () => {
  it("is crossed by no module of the app, its tests or the browser specs", () => {
    expect(Object.keys(sources)).toEqual(expect.arrayContaining([REGISTRY, "src/palette/entries.ts", "e2e/input.spec.ts", `${PLUGIN}/state.ts`]));
    expect(Object.entries(sources).flatMap(([path, text]) => violations(path, text).map((v) => `${path}: ${v}`))).toEqual([]);
  });

  it.each([
    ["a static import", "src/palette/entries.ts", `import { modeStore } from "../plugins/input/state";`],
    ["a type import", "src/store.ts", `import type { Mode } from "./plugins/input/state";`],
    ["a side-effect import of its index", "src/main.tsx", `import "./plugins/input";`],
    ["a re-export", "src/plugins/types.ts", `export * from "./input/state";`],
    ["a named re-export", "src/sdk.ts", `export { modeStore } from "./plugins/input/state";`],
    ["a dynamic import", "src/components/InputLock.tsx", "const state = () => import(`../plugins/input/state`);"],
    ["a computed dynamic import", "src/components/App.tsx", "const load = (id: string) => import(`../plugins/${id}/state`);"],
    ["an import type", "src/store.ts", `type Mode = import("./plugins/input/state").Mode;`],
    ["another plugin", "src/plugins/relay/state.ts", `import { loadDraft } from "../input/state";`],
    ["a test helper", "src/components/selectTest.ts", `import { modeStore } from "../plugins/input/state";`],
    ["a test", "src/inputLock.test.ts", `import { modeStore } from "./plugins/input/state";`],
    ["a test's mock", "src/sdk.test.ts", `vi.mock("./plugins/input/state", () => ({}));`],
    ["a browser spec", "e2e/input.spec.ts", `import { KEYS } from "../src/plugins/input/state";`],
    ["a glob", "src/palette/entries.ts", `import.meta.glob("../plugins/*/state.ts", { eager: true });`],
    ["another glob in the registry", REGISTRY, `import.meta.glob("./*/state.ts");`],
    ["the storage key", "src/layoutActions.ts", `localStorage.getItem("agentop.input.mode");`],
    ["a built storage key", "src/store.ts", "const key = (id: string) => `agentop.input.draft.${id}`;"],
  ])("fails on %s", (_, path, text) => {
    expect(violations(path, text)).not.toEqual([]);
  });

  it("lets the registry load the plugin, the plugin use itself, and others use the contract", () => {
    expect(violations(REGISTRY, `import.meta.glob("./*/index.tsx", { eager: true });`)).toEqual([]);
    expect(violations(`${PLUGIN}/index.tsx`, `import { modeStore } from "./state";`)).toEqual([]);
    expect(violations("src/layoutActions.ts", `import { UI_PLUGINS } from "./plugins/registry"; import("./settings");`)).toEqual([]);
  });
});
