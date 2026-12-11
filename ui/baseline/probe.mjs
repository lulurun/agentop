// node baseline/probe.mjs <out.json>  (after `npm run build`)
// What optional theme fonts and images can do under the built app's own CSP, per available engine.
import { chromium, firefox, webkit } from "@playwright/test";
import { existsSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { homedir } from "node:os";
import { extname, join, normalize } from "node:path";

const root = new URL("../../webdist/", import.meta.url).pathname;
const font = readFileSync(new URL("../node_modules/@fontsource/jetbrains-mono/files/jetbrains-mono-latin-400-normal.woff2", import.meta.url));
const types = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2" };
const csp = /Content-Security-Policy" content="([^"]+)"/.exec(readFileSync(join(root, "index.html"), "utf8"))[1];
const server = createServer((request, response) => {
  const path = normalize(request.url.split("?")[0]);
  if (path === "/probe.woff2") return response.writeHead(200, { "content-type": "font/woff2" }).end(font);
  if (path === "/probe-boot.js") return response.writeHead(200, { "content-type": "text/javascript" }).end("window.bootRan = true;");
  if (path === "/probe.html") {
    return response.writeHead(200, { "content-type": "text/html" }).end(`<!doctype html><head><meta http-equiv="Content-Security-Policy" content="${csp}"><script src="./probe-boot.js"></script></head><body><dialog></dialog></body>`);
  }
  try {
    const file = join(root, path === "/" ? "index.html" : path);
    response.writeHead(200, { "content-type": types[extname(file)] ?? "application/octet-stream" }).end(readFileSync(file));
  } catch {
    response.writeHead(404).end();
  }
});
await new Promise((done) => server.listen(0, "127.0.0.1", done));
const url = `http://127.0.0.1:${server.address().port}/probe.html`;

async function probe([font]) {
  // Encoded here, so a decoder that rejects it is not rejecting a hand-written file.
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 2;
  canvas.getContext("2d").fillRect(0, 0, 2, 2);
  const png = canvas.toDataURL("image/png").split(",")[1];
  const violations = [];
  document.addEventListener("securitypolicyviolation", (e) => violations.push(`${e.violatedDirective} ${e.blockedURI.slice(0, 20)}`));
  const bytes = () => Uint8Array.from(atob(font), (c) => c.charCodeAt(0));
  const out = { bootScript: window.bootRan === true };
  const face = async (name, source) => {
    try {
      const f = new FontFace(name, source);
      await f.load();
      document.fonts.add(f);
      return f.status;
    } catch (e) {
      return `failed: ${e.name}`;
    }
  };
  // IndexedDB bytes, as an imported package would hold them.
  const db = await new Promise((done, fail) => {
    const open = indexedDB.open("probe", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("fonts");
    open.onsuccess = () => done(open.result);
    open.onerror = () => fail(open.error);
  });
  await new Promise((done) => {
    const tx = db.transaction("fonts", "readwrite");
    tx.objectStore("fonts").put(bytes().buffer, "f");
    tx.oncomplete = done;
  });
  const stored = await new Promise((done) => {
    const get = db.transaction("fonts").objectStore("fonts").get("f");
    get.onsuccess = () => done(get.result);
  });
  out.fontFaceFromIndexedDB = await face("p-idb", stored);
  out.fontFaceCorruptBytes = await face("p-bad", new Uint8Array([1, 2, 3, 4]).buffer);
  out.fontFaceDataUrl = await face("p-data", `url(data:font/woff2;base64,${font})`);
  out.fontFaceBlobUrl = await face("p-blob", `url(${URL.createObjectURL(new Blob([bytes()]))})`);
  out.fontFaceSameOrigin = await face("p-origin", "url(./probe.woff2)");
  const image = (src) => new Promise((done) => {
    const i = new Image();
    i.onload = () => done("loaded");
    i.onerror = () => done("blocked or failed");
    i.src = src;
  });
  const raw = Uint8Array.from(atob(png), (c) => c.charCodeAt(0));
  out.imageDataUrl = await image(`data:image/png;base64,${png}`);
  out.imageBlobUrl = await image(URL.createObjectURL(new Blob([raw], { type: "image/png" })));
  out.createImageBitmapFromBytes = await createImageBitmap(new Blob([raw], { type: "image/png" })).then(() => "decoded", (e) => `failed: ${e.name}`);
  const style = document.createElement("style");
  style.textContent = ":root{--probe:1px} @layer a, b; @layer b { body { margin: 7px } }";
  document.head.append(style);
  out.injectedStyleText = getComputedStyle(document.documentElement).getPropertyValue("--probe") === "1px";
  const script = document.createElement("script");
  script.textContent = "window.inlineRan = true";
  document.head.append(script);
  out.inlineScriptBlocked = window.inlineRan !== true;
  out.documentFontsCheckUnknownFamily = document.fonts.check('13px "no-such-family"');
  out.documentFontsLoadUnknownFamily = (await document.fonts.load('13px "no-such-family"')).length;
  out.popover = "popover" in HTMLElement.prototype;
  out.cssHighlights = !!CSS.highlights;
  await new Promise((done) => setTimeout(done, 300));
  out.violations = violations;
  return out;
}

const results = { csp, engines: [], unverified: [] };
const cache = join(homedir(), ".cache/ms-playwright");
const builds = readdirSync(cache).flatMap((dir) => {
  const [kind, revision] = dir.split("-");
  const paths = { chromium: "chrome-linux64/chrome", chromium_headless_shell: "chrome-headless-shell-linux64/chrome-headless-shell" };
  const path = paths[kind] && join(cache, dir, paths[kind]);
  return path && existsSync(path) ? [{ label: `${kind} r${revision}`, type: chromium, options: { executablePath: path } }] : [];
});
for (const { label, type, options } of [...builds, { label: "firefox", type: firefox }, { label: "webkit", type: webkit }]) {
  try {
    const browser = await type.launch(options);
    const page = await browser.newPage();
    await page.goto(url);
    results.engines.push({ label, version: browser.version(), result: await page.evaluate(probe, [font.toString("base64")]) });
    await browser.close();
  } catch (error) {
    results.unverified.push({ label, reason: String(error.message).split("\n")[0] });
  }
}
results.unverified.push(
  ...["WebKit (Safari, iOS Safari, macOS WKWebView)", "WebKitGTK (Linux desktop app)", "WebView2 (Windows desktop app)", "Gecko (Firefox)", "installed PWA", "real touch devices", "VoiceOver, TalkBack, NVDA"]
    .map((label) => ({ label, reason: "not run on this machine" })),
);
server.close();
writeFileSync(process.argv[2], JSON.stringify(results, null, 2));
console.log(JSON.stringify(results, null, 1));
