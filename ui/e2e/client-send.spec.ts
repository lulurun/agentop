import { expect, test, type Page } from "@playwright/test";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";

const services: Service[] = [];
test.afterEach(async () => { await Promise.all(services.splice(0).map((service) => service.dispose())); });

async function signIn(page: Page, service: Service) {
  const response = await page.request.post(`${service.url}/api/v2/auth/clients`, {
    headers: { Authorization: `Bearer ${service.token}` }, data: { name: "client send browser" },
  });
  expect(response.ok()).toBe(true);
  return response.json() as Promise<{ token: string; client_id: string; expires_in: number }>;
}
async function switchTo(page: Page, alias: string) {
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio", { name: new RegExp(alias) }).click();
  await expect(page.locator(".switcher-current")).toContainText(alias);
}
function records(service: Service, pid: number): string[] {
  return readFileSync(join(service.root, `terminal-${pid}.jsonl`), "utf8").split("\n").filter(Boolean)
    .map((line) => Buffer.from(JSON.parse(line), "base64").toString("utf8"));
}

test("captured source CLI resolves UI aliases and writes exact text/files to a background terminal without server delivery APIs", async ({ page, context }) => {
  test.setTimeout(150_000);
  const source = await new Service("source-box").recordingAgents().start();
  const destination = await new Service("destination-box").recordingAgents().start();
  services.push(source, destination);
  const a = await signIn(page, source);
  const b = await signIn(page, destination);
  const headers = (token: string) => ({ Authorization: `Bearer ${token}` });
  const create = async (service: Service, token: string) => {
    const response = await page.request.post(`${service.url}/api/v2/sessions`, {
      headers: headers(token), data: { tool: "claude", name: "Worker", cwd: service.root },
    });
    expect(response.ok()).toBe(true);
    const row = await response.json();
    await expect.poll(async () => (await (await page.request.get(`${service.url}/api/v2/sessions/${row.id}`, { headers: headers(token) })).json()).status,
      { timeout: 25_000 }).toBe("running");
    return (await (await page.request.get(`${service.url}/api/v2/sessions/${row.id}`, { headers: headers(token) })).json()) as { id: string; pid: number };
  };
  const src = await create(source, a.token);
  const dst = await create(destination, b.token);
  const connections = [
    { id: "home", label: "source-box", alias: "Source", url: source.url, token: a.token, clientId: a.client_id, expiresAt: Date.now() + a.expires_in * 1000 },
    { id: "destination", label: "destination-box", alias: "Desk", url: destination.url, token: b.token, clientId: b.client_id, expiresAt: Date.now() + b.expires_in * 1000 },
  ];
  await page.addInitScript((connections) => {
    localStorage.setItem("agentop.connections", JSON.stringify(connections));
    localStorage.setItem("agentop.active", JSON.stringify("home"));
    localStorage.setItem("agentop.input.mode", "terminal");
    localStorage.setItem("agentop.renderer", "dom");
  }, connections);
  const chunks: string[] = [];
  page.on("request", (request) => { if (/\/assets\/client-[^/]+\.js/.test(request.url())) chunks.push(request.url()); });
  await page.goto(source.url);
  await expect(page.locator(".link-connected")).toBeVisible();
  await page.getByRole("navigation", { name: "Sessions", exact: true }).getByRole("button", { name: /^Worker/ }).click();
  await expect(page.getByTestId("terminal")).toContainText("fake agent ready", { timeout: 20_000 });
  expect(chunks).toEqual([]);
  expect((await page.request.patch(`${source.url}/api/v2/plugins/remote-send`, { headers: headers(a.token), data: { enabled: true } })).ok()).toBe(true);
  await expect.poll(() => page.evaluate(() => typeof window.agentop.plugin.remote_send)).toBe("function");
  expect(chunks).toHaveLength(1);
  await switchTo(page, "Desk");
  await expect.poll(() => page.evaluate(() => window.agentop.getSessions("Desk").state)).toBe("ready");
  expect(await page.evaluate(() => window.agentop.getSession("Desk", "Worker")?.sessionId)).toBe(dst.id);
  await switchTo(page, "Source");
  await expect(page.getByTestId("terminal")).toContainText("fake agent ready");
  const forbidden: string[] = [];
  const discovery: string[] = [];
  await page.route("**/api/v2/**", async (route) => {
    const url = new URL(route.request().url());
    if (/\/(send|submit-prompt|prompt-target)(\/|$)/.test(url.pathname)) forbidden.push(url.pathname);
    if (route.request().method() === "GET" && /\/sessions(\/[^/]+)?$/.test(url.pathname)) discovery.push(url.pathname);
    await route.continue();
  });
  const invoke = async (args: string[]) => {
    const read = source.runFromPane(src.id, args);
    await expect.poll(() => read(), { timeout: 55_000 }).toBeTruthy();
    const result = read()!;
    return { ...result, result: JSON.parse(result.stdout) };
  };
  let dropNextEnter = false;
  const dropped = new Set<string>();
  await page.routeWebSocket((url) => url.port === String(destination.port) && url.pathname.endsWith(`/sessions/${dst.id}/terminal`), (route) => {
    const server = route.connectToServer();
    route.onMessage((message) => {
      if (typeof message === "string") {
        const frame = JSON.parse(message);
        if (dropNextEnter && frame.type === "input" && frame.data === "\r") { dropped.add(frame.id); dropNextEnter = false; }
      }
      server.send(message);
    });
    server.onMessage((message) => {
      if (typeof message === "string") {
        const frame = JSON.parse(message);
        if (frame.type === "input-ack" && dropped.has(frame.id)) return;
      }
      route.send(message);
    });
  });
  const text = "日本語 🧪\n$(literal); `literal` | $HOME\nlast line";
  const sent = await invoke(["remote", "send", "--service", source.url, "--connection", "Desk", "--session", "Worker", "--text", text, "--json"]);
  expect(sent.code).toBe(0);
  expect(sent.result).toMatchObject({ status: "ok", value: { status: "accepted", target: { hostId: "destination", sessionId: dst.id } } });
  await expect.poll(() => records(destination, dst.pid)).toEqual([`\x1b[200~${text}\x1b[201~\r`]);
  expect(records(source, src.pid)).toEqual([]);

  const file = join(source.root, "binary.bin");
  writeFileSync(file, Buffer.from([0, 255, 13, 10, 27]));
  const fileResult = await invoke(["remote", "send", "--service", source.url, "--connection", "Desk", "--session", "Worker", "--file", file, "--json"]);
  expect(fileResult.code).toBe(0);
  await expect.poll(() => records(destination, dst.pid).length).toBe(2);
  expect(records(destination, dst.pid)[1]).toContain("File content (encoding=base64)\nfilename=\"binary.bin\"\nbytes=5\nsha256=");
  expect(records(destination, dst.pid)[1]).toContain("AP8NChs=");
  await page.evaluate((id) => localStorage.setItem(`agentop.input.draft.${id}`, "user draft"), dst.id);
  const blocked = await invoke(["remote", "send", "--service", source.url, "--connection", "Desk", "--session", "Worker", "--text", "blocked", "--json"]);
  expect(blocked.code).toBe(1);
  expect(blocked.result.reason).toContain("draft");
  expect(records(destination, dst.pid)).toHaveLength(2);
  await page.evaluate((id) => localStorage.removeItem(`agentop.input.draft.${id}`), dst.id);

  const other = await context.newPage();
  await other.goto(source.url);
  await expect(other.getByTestId("terminal")).toContainText("fake agent ready", { timeout: 15_000 });
  const competing = await invoke(["client-call", "getHosts", "--service", source.url, "--json"]);
  expect(competing.result).toMatchObject({ status: "failed" });
  expect(competing.result.reason).toContain("Multiple");
  await other.close();
  await expect.poll(async () => (await page.request.post(`${source.url}/api/v2/client-calls`, {
    headers: headers(a.token), data: { version: 1, id: `${Date.now()}-abcdefghijklmnopqrstuv`, source: src.id, method: "getHosts", arguments: [] },
  })).status()).toBe(200);

  const requestId = `${Date.now()}-abcdefghijklmnopqrstuv`;
  const body = { version: 1, id: requestId, source: src.id, method: "plugin.remote_send", arguments: ["once", "Worker", "Desk"] };
  const first = await page.request.post(`${source.url}/api/v2/client-calls`, { headers: headers(a.token), data: body });
  expect((await first.json()).status).toBe("ok");
  expect((await page.request.post(`${source.url}/api/v2/client-calls`, { headers: headers(a.token), data: body })).status()).toBe(409);
  await expect.poll(() => records(destination, dst.pid).length).toBe(3);
  expect(records(destination, dst.pid)[2]).toBe("\x1b[200~once\x1b[201~\r");

  dropNextEnter = true;
  const uncertain = await invoke(["remote", "send", "--service", source.url, "--connection", "Desk", "--session", "Worker", "--text", "ack lost", "--json"]);
  expect(uncertain.code).toBe(2);
  expect(uncertain.result.status).toBe("unknown");
  await expect.poll(() => records(destination, dst.pid).length).toBe(4);
  expect(records(destination, dst.pid)[3]).toBe("\x1b[200~ack lost\x1b[201~\r");
  const afterUnknown = await invoke(["remote", "send", "--service", source.url, "--connection", "Desk", "--session", "Worker", "--text", "no replay", "--json"]);
  expect(afterUnknown.result.status).toBe("failed");
  expect(afterUnknown.result.reason).toContain("draft");
  expect(records(destination, dst.pid)).toHaveLength(4);

  expect((await page.request.patch(`${source.url}/api/v2/plugins/remote-send`, { headers: headers(a.token), data: { enabled: false } })).ok()).toBe(true);
  const disabled = await invoke(["client-call", "plugin.remote_send", "--arguments", JSON.stringify(["blocked", "Worker", "Desk"]), "--service", source.url, "--json"]);
  expect(disabled.result.status).toBe("failed");
  expect(disabled.result.reason).toContain("disabled");
  expect(records(destination, dst.pid)).toHaveLength(4);
  expect(forbidden).toEqual([]);
  expect(discovery).toEqual([]);
});
