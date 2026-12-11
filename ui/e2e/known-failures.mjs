// Usage: PLAYWRIGHT_JSON_OUTPUT_NAME=out.json npx playwright test --reporter=list,json; node e2e/known-failures.mjs out.json
// Checks that the failures are exactly known-failures.json: same test, same line, same signature. It never turns a failure into success.
import { readFileSync } from "node:fs";

const known = JSON.parse(readFileSync(new URL("./known-failures.json", import.meta.url), "utf8"));
const report = JSON.parse(readFileSync(process.argv[2], "utf8"));
const strip = (text) => text.replace(/\x1b\[[0-9;]*m/g, "");
const failed = [];
const walk = (suite) => {
  for (const spec of suite.specs ?? []) {
    for (const test of spec.tests) {
      const result = test.results.at(-1);
      if (result?.status === "passed" || test.status === "skipped") continue;
      failed.push({ id: `${spec.file} > ${spec.title}`, line: result?.error?.location?.line, text: strip(result?.error?.message ?? "") });
    }
  }
  (suite.suites ?? []).forEach(walk);
};
report.suites.forEach(walk);

const problems = [];
for (const f of failed) {
  const k = known.find((entry) => entry.id === f.id);
  if (!k) problems.push(`NEW failure: ${f.id} (line ${f.line})`);
  else if (k.line !== f.line || !f.text.includes(k.signature)) problems.push(`DIFFERENT failure under a known ID: ${f.id} (line ${f.line})`);
}
for (const k of known) if (!failed.some((f) => f.id === k.id)) problems.push(`known failure no longer fails (update the list): ${k.id}`);
console.log(problems.length ? problems.join("\n") : `${failed.length} failures, all exactly as listed`);
process.exit(problems.length ? 1 : 0);
