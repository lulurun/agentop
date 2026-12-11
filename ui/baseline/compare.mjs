// node baseline/compare.mjs <expected> <actual> [--tolerance=2] [--max-pixels=0]
// Exits 1 on any scene whose image or computed styles differ, or that only one side has.
import { chromium } from "@playwright/test";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";

const args = process.argv.slice(2);
const [expected, actual] = args.filter((a) => !a.startsWith("--"));
const option = (name, fallback) => Number(args.find((a) => a.startsWith(`--${name}=`))?.split("=")[1] ?? fallback);
// Antialiasing of text and rounded edges varies by up to 2/255 between identical runs.
const tolerance = option("tolerance", 2);
const maxPixels = option("max-pixels", 0);
const list = (root, dir = root) => readdirSync(dir).flatMap((name) => {
  const path = join(dir, name);
  return statSync(path).isDirectory() ? list(root, path) : [relative(root, path)];
});
const files = [...new Set([...list(expected), ...list(actual)])].filter((f) => /^(dark|light)-.*\.(png|json)$/.test(f)).sort();

const browser = await chromium.launch();
const page = await browser.newPage();
const uri = (path) => `data:image/png;base64,${readFileSync(path).toString("base64")}`;
let failed = 0;
const counts = { png: 0, json: 0 };
for (const file of files) {
  const [a, b] = [join(expected, file), join(actual, file)];
  counts[file.endsWith(".png") ? "png" : "json"]++;
  const fail = (why) => { failed++; console.log(`${file}: ${why}`); };
  if (!existsSync(a) || !existsSync(b)) { fail(`only in ${existsSync(a) ? "expected" : "actual"}`); continue; }
  if (readFileSync(a).equals(readFileSync(b))) continue;
  if (file.endsWith(".json")) { fail("styles or scene record differ"); continue; }
  const diff = await page.evaluate(async ([one, two, tolerance]) => {
    const load = async (src) => {
      const image = new Image();
      image.src = src;
      await image.decode();
      const canvas = new OffscreenCanvas(image.width, image.height);
      const context = canvas.getContext("2d");
      context.drawImage(image, 0, 0);
      return context.getImageData(0, 0, image.width, image.height);
    };
    const [x, y] = [await load(one), await load(two)];
    if (x.width !== y.width || x.height !== y.height) return { size: `${x.width}x${x.height} != ${y.width}x${y.height}` };
    let pixels = 0;
    for (let i = 0; i < x.data.length; i += 4) {
      if ([0, 1, 2, 3].some((k) => Math.abs(x.data[i + k] - y.data[i + k]) > tolerance)) pixels++;
    }
    return { pixels };
  }, [uri(a), uri(b), tolerance]);
  if (diff.size) fail(diff.size);
  else if (diff.pixels > maxPixels) fail(`${diff.pixels} pixels differ`);
}
await browser.close();
console.log(`compared ${counts.png} images and ${counts.json} JSON files; ${failed} differ (channel tolerance ${tolerance}, max ${maxPixels} pixels)`);
process.exit(failed ? 1 : 0);
