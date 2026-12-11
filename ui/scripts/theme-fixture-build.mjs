import { build } from "vite";
import { fixtureRuntime } from "../e2e/theme-fixtures.ts";

const outDir = process.argv[2];
if (!outDir) throw new Error("Pass a temporary test build output directory.");
await build({ plugins: [fixtureRuntime()], build: { outDir } });
