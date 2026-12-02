import { chromium, expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { basename, join } from "node:path";
import { Service } from "./service";
import { startProxy } from "./proxy";

type Session = { id: string; pid: number; project: string; status: string; display_name: string; managed: boolean };
const API = "/api/v2";
const BRIDGE = `${API}/plugins/remote-bridge`;
const services: Service[] = [];
const cleanup: (() => Promise<unknown>)[] = [];
test.afterEach(async () => {
  try {
    for (const close of cleanup.splice(0).reverse()) await close();
  } finally {
    await Promise.all(services.splice(0).map((s) => s.dispose()));
  }
});

async function service(name: string) {
  const s = new Service(name).recordingAgents();
  services.push(s);
  return s.start();
}

async function signIn(request: APIRequestContext, s: Service, ttlSeconds?: number) {
  const response = await request.post(s.url + API + "/auth/clients", {
    headers: { Authorization: `Bearer ${s.token}` },
    data: { name: "bridge fixture", ttl_seconds: ttlSeconds },
  });
  expect(response.ok()).toBe(true);
  const { token, client_id, expires_in } = await response.json();
  return { headers: { Authorization: `Bearer ${token}` }, token, client_id, expiresAt: Date.now() + expires_in * 1000 };
}

async function switchTo(page: Page, name: string) {
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio", { name, exact: true }).click();
  await expect(page.locator(".switcher-current")).toContainText(name);
}

async function connect(page: Page, address: string, name: string) {
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "Connect to a service" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Address").fill(address);
  await dialog.getByLabel("Name", { exact: true }).fill(name);
  await dialog.getByRole("button", { name: "Test connection" }).click();
  await dialog.getByRole("button", { name: "Add and connect" }).click();
  await expect(page.locator(".link-connected")).toBeVisible();
  await expect(page.locator(".switcher-current")).toContainText(name);
}

function certificates(root: string) {
  const run = (tool: string, ...args: string[]) => execFileSync(tool, args, { cwd: root, stdio: "pipe" });
  run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=Agentop fixture CA",
    "-keyout", "ca.key", "-out", "ca.pem");
  run("openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=source.bridge.test",
    "-keyout", "leaf.key", "-out", "leaf.csr");
  writeFileSync(join(root, "leaf.ext"), "subjectAltName=DNS:source.bridge.test,DNS:dest.bridge.test\nextendedKeyUsage=serverAuth\n");
  run("openssl", "x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
    "-days", "1", "-extfile", "leaf.ext", "-out", "leaf.pem");
  const nss = join(root, ".pki", "nssdb");
  mkdirSync(nss, { recursive: true });
  run("certutil", "-N", "-d", `sql:${nss}`, "--empty-password");
  run("certutil", "-A", "-d", `sql:${nss}`, "-n", "bridge fixture CA", "-t", "C,,", "-i", "ca.pem");
  return { cert: readFileSync(join(root, "leaf.pem")), key: readFileSync(join(root, "leaf.key")) };
}

function frames(s: Service, session: Session): Buffer[] {
  const log = join(s.root, `terminal-${session.pid}.jsonl`);
  if (!existsSync(log)) return [];
  return readFileSync(log, "utf8").split("\n").filter(Boolean).map((line) => Buffer.from(JSON.parse(line), "base64"));
}

function terminalFrame(text: string) {
  return Buffer.from(`\x1b[200~${text}\x1b[201~\r`);
}

test("remote bridge delivers from a managed CLI through the bound browser to destination tmux", async ({ request }, info) => {
  test.setTimeout(150_000);
  const a = await service("source-A");
  const b = await service("destination-B");
  const tls = certificates(a.root);
  const sourceProxy = await startProxy(a.port, { host: "127.0.0.1", tls });
  cleanup.push(sourceProxy.close);
  let downgrade = false;
  let redirects = 0;
  let dropSubmissionResponse = false;
  const lostResponses: number[] = [];
  const destProxy = await startProxy(b.port, {
    host: "127.0.0.1", tls,
    redirect: (path, method) => {
      if (downgrade && method === "GET" && path === API + "/sessions") {
        redirects++;
        return b.url + API + "/sessions";
      }
    },
    dropResponse: (path, method, status) => {
      if (!dropSubmissionResponse || method !== "POST" || !path.includes("/submit-prompt/")) return false;
      lostResponses.push(status);
      return true;
    },
  });
  cleanup.push(destProxy.close);
  const sourceUrl = `https://source.bridge.test:${sourceProxy.port}/agentop`;
  const destUrl = `https://dest.bridge.test:${destProxy.port}/agentop`;
  const launch = async (home: string) => {
    const browser = await chromium.launch({
      args: ["--host-resolver-rules=MAP *.bridge.test 127.0.0.1", "--no-proxy-server"],
      env: {
        ...process.env, HOME: home, XDG_DATA_HOME: join(home, ".local/share"),
        XDG_CONFIG_HOME: join(home, ".config"), XDG_CACHE_HOME: join(home, ".cache"),
      },
    });
    cleanup.push(() => browser.close());
    return browser.newPage();
  };
  const untrusted = await launch(b.root);
  await expect(untrusted.goto(sourceUrl + "/")).rejects.toThrow("ERR_CERT_AUTHORITY_INVALID");
  await untrusted.close();
  const page = await launch(a.root);
  await expect(page.goto(sourceUrl.replace("source.bridge.test", "wrong.bridge.test") + "/"))
    .rejects.toThrow("ERR_CERT_COMMON_NAME_INVALID");
  const ax = await signIn(request, a);
  const bx = await signIn(request, b);
  const expired = await signIn(request, b, 1);
  const api = async (s: Service, path: string, method = "GET", data?: object) => {
    const response = await request.fetch(s.url + API + path, { method, data, headers: s === a ? ax.headers : bx.headers });
    expect(response.ok(), `${method} ${path}: ${await response.text()}`).toBe(true);
    return response.json();
  };
  const start = (s: Service, name: string, project = "default") =>
    api(s, "/sessions", "POST", { name, project, tool: "claude", cwd: join(s.root, "project") });
  const running = async (s: Service, id: string): Promise<Session> => {
    let row: Session;
    await expect.poll(async () => {
      row = await api(s, `/sessions/${id}`);
      return row.status;
    }).toBe("running");
    await expect.poll(() => s.tmux("display-message", "-p", "-t", `=${id}:`, "#{bracket_paste_flag}").trim()).toBe("1");
    return row!;
  };
  await api(a, "/plugins/remote-bridge", "PATCH", { enabled: true });
  const x = await running(a, (await start(a, "source-x")).id);
  const y = await running(b, (await start(b, "target-y")).id);
  await api(b, "/plugins/projects/projects", "POST", { name: "work", tool: "claude" });
  let role: { status: string; session: string };
  await expect.poll(async () => (role = await api(b, "/projects/work/prompt-target")).status, { timeout: 30_000 }).toBe("resolved");
  const coordinator = await running(b, role!.session);
  const decoy = await running(b, (await start(b, "target-y", "work")).id);
  await api(b, "/plugins/project-relay", "PATCH", { enabled: true });
  const pilot = await api(b, "/plugins/project-relay/projects", "POST", {
    name: "relay-fixture", paxton: { tool: "claude" }, fox: { tool: "codex" },
  });
  const paxton = await running(b, pilot.paxton_session);
  const unmanagedId = "claude-unmanaged-target";
  b.tmux("new-session", "-d", "-s", unmanagedId, join(b.root, "bin", "claude"));
  await expect.poll(async () => {
    const rows: Session[] = await api(b, "/sessions");
    return rows.find((row) => row.id === unmanagedId);
  }).toMatchObject({ status: "running", managed: false });

  await expect.poll(async () => (await request.get(b.url + API + "/sessions", { headers: expired.headers })).status()).toBe(401);
  await page.addInitScript((saved) => {
    localStorage.setItem("agentop.renderer", "dom");
    if (!localStorage.getItem("agentop.connections")) localStorage.setItem("agentop.connections", JSON.stringify([saved]));
  }, { id: "expired-fixture", label: "Expired Desk", url: destUrl,
    token: expired.token, clientId: expired.client_id, expiresAt: expired.expiresAt });
  await page.goto(`${sourceUrl}/#token=${a.token}`);
  await connect(page, `${destUrl}#token=${b.token}`, "Desk");
  await switchTo(page, "source-A");

  const path = `${BRIDGE}/sessions/${x.id}`;
  const attached = page.waitForResponse((response) => response.url() === sourceUrl + path + "/attach" && response.ok());
  const terminal = page.waitForEvent("websocket", (socket) => {
    const url = new URL(socket.url());
    return url.protocol === "wss:" && url.pathname.endsWith(`/sessions/${x.id}/terminal`) && url.searchParams.get("attachment") === "true";
  });
  await page.getByRole("navigation", { name: "Sessions", exact: true }).getByText("source-x", { exact: true }).click();
  const { capability } = await (await attached).json();
  await terminal;
  const competitor = await request.post(a.url + path + "/claim", { headers: ax.headers, data: { capability } });
  expect(competitor.status()).toBe(403);
  let unmanaged: { status: number; stdout: string } | undefined;
  try {
    a.cli(["remote", "list", "--json"], x.id);
  } catch (error) {
    unmanaged = error as typeof unmanaged;
  }
  expect(unmanaged?.status).toBe(1);
  expect(JSON.parse(unmanaged!.stdout)).toEqual({ status: "failed", reason: "unverified_source_session" });

  await switchTo(page, "Desk");
  const destinationClient = await page.evaluate(() => {
    const entries = JSON.parse(localStorage.getItem("agentop.connections") ?? "[]");
    return entries.find((entry: { alias?: string }) => entry.alias === "Desk");
  });
  expect(destinationClient.token).toBeTruthy();
  const traffic: { url: string; body: string; authorization?: string }[] = [];
  page.on("request", (r) => {
    traffic.push({ url: r.url(), body: r.postData() ?? "", authorization: r.headers().authorization });
  });

  const log: { label: string; code: number; result: object }[] = [];
  async function cli(label: string, args: string[], status: string, reason: string, input?: Buffer) {
    const read = a.runFromPane(x.id, ["remote", ...args, "--json"], input);
    let result: ReturnType<typeof read>;
    await expect.poll(() => !!(result = read()), { timeout: 40_000 }).toBe(true);
    expect(result!.stdout, `${label}: ${result!.stderr}`).toBeTruthy();
    const parsed = JSON.parse(result!.stdout);
    expect(parsed, label).toMatchObject({ status, reason });
    expect(result!.code, label).toBe(status === "unknown" ? 2 : status === "failed" ? 1 : 0);
    log.push({ label, code: result!.code, result: parsed });
    return parsed;
  }
  const session = ["send", "--connection", "Desk", "--session", "default/target-y"];
  const message = "私的な 🧪\r\n\t$(echo literal); `echo literal` | $HOME >file\n";
  const listing = await cli("saved aliases", ["list"], "listed", "listed");
  expect(listing.inventory.connections).toEqual(["Desk", "Expired Desk", "source-A"]);
  const inventory = await cli("destination inventory", ["list", "--connection", "Desk"], "listed", "listed");
  expect(inventory.inventory.projects).toContain("work");
  expect(inventory.inventory.sessions).toContainEqual({ project: "default", session: y.id, name: "target-y" });
  await cli("ambiguous session", ["send", "--connection", "Desk", "--session", "target-y", "--text", "blocked"],
    "failed", "ambiguous_target");
  const direct = await cli("Unicode stdin", [...session, "--stdin"], "submitted", "submitted", Buffer.from(message));
  expect(direct.target).toEqual({ connection: "Desk", project: "default", session: y.id, name: "target-y" });
  await expect.poll(() => frames(b, y)).toEqual([terminalFrame(message)]);
  expect(frames(b, decoy)).toEqual([]);

  const coordinatorMessage = "Coordinator fixture — second service";
  const byProject = await cli("existing Coordinator", ["send", "--connection", "Desk", "--project", "work",
    "--text", coordinatorMessage], "submitted", "submitted");
  expect(byProject.target.session).toBe(coordinator.id);
  await expect.poll(() => frames(b, coordinator).filter((frame) => frame.equals(terminalFrame(coordinatorMessage)))).toHaveLength(1);
  const paxtonMessage = "Paxton fixture — recorded role";
  const byRelay = await cli("existing Paxton", ["send", "--connection", "Desk", "--project", "relay-fixture",
    "--text", paxtonMessage], "submitted", "submitted");
  expect(byRelay.target.session).toBe(paxton.id);
  await expect.poll(() => frames(b, paxton).filter((frame) => frame.equals(terminalFrame(paxtonMessage)))).toHaveLength(1);

  const binary = Buffer.from(Array.from({ length: 1024 }, (_, n) => n % 256));
  const file = join(a.root, "blob '🧪'.bin");
  writeFileSync(file, binary);
  await cli("binary source file", [...session, "--file", file], "submitted", "submitted");
  await expect.poll(() => frames(b, y).length).toBe(2);
  const received = frames(b, y)[1];
  const sha256 = createHash("sha256").update(binary).digest("hex");
  const envelope = `File content (encoding=base64)\nfilename=${JSON.stringify(basename(file)).replace("🧪", "\\ud83e\\uddea")}\nbytes=${binary.length}\nsha256=${sha256}\n\n`;
  const encoded = received.subarray(Buffer.byteLength("\x1b[200~" + envelope), -Buffer.byteLength("\x1b[201~\r"));
  expect(received).toEqual(terminalFrame(envelope + binary.toString("base64")));
  const decoded = Buffer.from(encoded.toString("ascii"), "base64");
  expect(decoded).toEqual(binary);
  expect(createHash("sha256").update(decoded).digest("hex")).toBe(sha256);

  await cli("unsafe terminal input", [...session, "--stdin"], "failed", "invalid_payload", Buffer.from("text\x1b[201~"));
  await cli("oversized prompt", [...session, "--stdin"], "failed", "invalid_payload", Buffer.alloc(100_001, 120));
  writeFileSync(file + ".large", Buffer.alloc(512 * 1024 + 1));
  await cli("oversized file", [...session, "--file", file + ".large"], "failed", "payload_too_large");
  await cli("unmanaged target", ["send", "--connection", "Desk", "--session", unmanagedId, "--text", "withheld"],
    "failed", "target_not_writable");
  const discoveryUrl = destUrl + API + "/sessions";
  const discoveries = () => traffic.filter((r) => r.url === discoveryUrl).length;
  const destinationLookups = discoveries();
  await cli("expired saved credential", ["send", "--connection", "Expired Desk", "--session", y.id, "--text", "withheld"],
    "failed", "destination_signed_out");
  expect(discoveries()).toBe(destinationLookups);
  expect(traffic.some((r) => r.authorization === `Bearer ${expired.token}`)).toBe(false);

  const probe = traffic.filter((r) => r.url.startsWith(destUrl) && r.url.includes("/submit-prompt/"));
  expect(probe.length).toBe(4);
  expect(probe.every((r) => r.authorization === `Bearer ${destinationClient.token}`)).toBe(true);
  expect(traffic.filter((r) => r.url.startsWith(sourceUrl)).every((r) =>
    ![r.url, r.body, r.authorization].some((value) =>
      [destinationClient.token, expired.token, b.token].some((secret) => value?.includes(secret))),
  )).toBe(true);
  expect(probe.every((r) => !r.body.includes(file))).toBe(true);

  downgrade = true;
  await cli("TLS redirect to HTTP", [...session, "--text", "withheld"], "failed", "destination_unavailable");
  downgrade = false;
  expect(redirects).toBe(1);
  expect(traffic.some((r) => r.url.startsWith(b.url))).toBe(false);

  const submitUrl = `${destUrl}${API}/sessions/${y.id}/submit-prompt/`;
  await page.route(submitUrl + "*", async (route) => {
    if (route.request().method() === "POST") {
      await api(b, `/sessions/${y.id}`, "PATCH", { display_name: "renamed-y" });
    }
    await route.continue();
  });
  await cli("target changed after resolution", [...session, "--text", "withheld"], "failed", "stale_target");
  await page.unroute(submitUrl + "*");
  await api(b, `/sessions/${y.id}`, "PATCH", { display_name: "target-y" });
  expect(frames(b, y)).toHaveLength(2);

  const lostResponseText = "delivered once despite a lost destination receipt";
  dropSubmissionResponse = true;
  await cli("lost destination response", [...session, "--text", lostResponseText], "unknown", "dispatch_unconfirmed");
  dropSubmissionResponse = false;
  await expect.poll(() => frames(b, y).length).toBe(3);
  expect(frames(b, y)[2]).toEqual(terminalFrame(lostResponseText));
  expect(lostResponses[0]).toBe(200);
  expect(lostResponses.slice(1).every((status) => status === 409)).toBe(true);

  const grantUrl = `${sourceUrl}${path}/requests/*/dispatch`;
  let lostGrant = 0;
  await page.route(grantUrl, async (route) => {
    const headers = await route.request().allHeaders();
    const forward = () => request.post(route.request().url().replace(sourceUrl, a.url), {
      data: route.request().postDataJSON(), headers: { Authorization: headers.authorization },
    });
    const reply = await forward();
    expect(await reply.json()).toEqual({ granted: true });
    lostGrant++;
    expect((await forward()).status()).toBe(409);
    await route.abort();
  });
  await cli("lost dispatch grant", [...session, "--text", "withheld"], "unknown", "request_timed_out");
  await page.unroute(grantUrl);
  expect(lostGrant).toBe(1);
  expect(frames(b, y)).toHaveLength(3);
  expect(traffic.filter((r) => r.url.startsWith(submitUrl) && r.body.includes(lostResponseText)).length).toBe(1);
  expect(traffic.filter((r) => r.url.startsWith(submitUrl)).length).toBe(4);

  await switchTo(page, "source-A");
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "source-A status" }).click();
  const alias = page.getByRole("region", { name: "Service", exact: true }).getByLabel("Name");
  await alias.fill("Desk");
  await cli("ambiguous alias", [...session, "--text", "withheld"], "failed", "ambiguous_connection");
  await alias.fill("");
  const revoked = await request.delete(b.url + API + `/auth/clients/${destinationClient.clientId}`, { headers: bx.headers });
  expect(revoked.status()).toBe(204);
  await cli("revoked destination client", [...session, "--text", "withheld"], "failed", "destination_signed_out");
  expect(frames(b, y)).toHaveLength(3);

  await api(a, "/plugins/remote-bridge", "PATCH", { enabled: false });
  await expect.poll(() => existsSync(join(a.root, "state/state/remote-bridge/ingress.sock"))).toBe(false);
  const disabled = a.runFromPane(x.id, ["remote", "list", "--json"]);
  await expect.poll(disabled).toMatchObject({ code: 1, stdout: "", stderr: expect.stringContaining("plugin is disabled") });
  expect((await request.post(a.url + path + "/claim", { headers: ax.headers, data: { capability } })).status()).toBe(404);
  await info.attach("bridge-evidence", { contentType: "application/json", body: JSON.stringify({
    receipts: log, exactStdinBytes: Buffer.byteLength(message), binary: { bytes: decoded.length, sha256 },
    crossClientClaim: 403, lostGrant, duplicateGrant: 409, destinationPostsBeforeFaults: probe.length,
    lostDestinationResponse: { upstreamStatusCodes: lostResponses, terminalSubmissions: 1 },
    tls: { trustedWss: true, unknownAuthorityRejected: true, wrongHostnameRejected: true, downgradeRedirects: redirects },
    disabled: { cliExit: 1, ingressRemoved: true, oldRouteStatus: 404 },
  }, null, 2) });
});
