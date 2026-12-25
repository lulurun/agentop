import type { PluginClient } from "../plugins/types";
import type { components } from "./schema";

type Schemas = components["schemas"];

export type Health = Schemas["Health"];
export type ClientToken = Schemas["ClientToken"];
export type ClientInfo = Schemas["ClientInfo"];
export type LoginMethod = Schemas["LoginMethod"];
export type ToolInfo = Schemas["ToolInfo"];
export type DirListing = Schemas["DirListing"];
export type VersionInfo = Schemas["VersionInfo"];
export type UpdateRun = Schemas["UpdateRun"];
export type StartTool = Schemas["StartTool"];
export type StartModel = Schemas["StartModel"];
export type ServiceInfo = Omit<Schemas["ConnInfo"], "tools">;
export type DiagnosticsReport = Schemas["DiagnosticsReport"];
export type UpdateInfo = Omit<Schemas["UpdateState"], "version">;

export interface TokenUsage {
  input_tokens: number;
  output_tokens: number;
  cache_creation_input_tokens: number;
  cache_read_input_tokens: number;
}

/** Why a start failed, and whether that is certain (docs/0_04_sessions.md 6). */
export interface StartFailure {
  reason: string;
  confirmed: boolean;
  why: string;
  message: string;
  evidence: {
    stage?: string;
    seconds?: Record<string, number>;
    slow?: { name: string; seconds: number }[];
    remedies?: string[];
    screen?: string[];
  };
}

/** A row of the events socket's `session` topic (docs/0_09_api.md 8.1). */
export interface Session {
  id: string;
  display_name: string;
  description: string;
  tool: string | null;
  status: "starting" | "running" | "exited" | "failed";
  step: "creating" | "launching" | "waiting" | "confirming" | null;
  error: string | null;
  failure?: StartFailure | null;
  managed: boolean;
  project?: string | null;
  readonly: boolean;
  human_input: "normal" | "guarded" | "locked";
  human_input_notice: string;
  counted: boolean;
  attachable: boolean;
  cwd: string;
  created_at: number | null;
  pid: number | null;
  runtime_seconds: number | null;
  memory_mb: number | null;
  ai_title?: string | null;
  session_id?: string | null;
  bridge_url?: string | null;
  token_usage?: TokenUsage | null;
  tmux: { session: string; clients: number } | null;
  [key: string]: unknown;
}

/** An ended session agentop started, as History lists it. */
export interface HistoryItem {
  id: string;
  name: string;
  description: string;
  tool: string;
  cwd: string;
  project: string;
  session_id: string;
  title?: string | null;
  created_at?: number | null;
  ended_at?: number | null;
  last_active: number;
}

/** How many past sessions the app asks for, keeps and shows of one project. */
export const RECENT_PAST = 20;
/** Past sessions kept from the older pages the user opened, and the longest search the service takes. */
export const OLDER_PAST_KEPT = 200;
export const PAST_QUERY_MAX = 100;

/** One page of a project's past sessions: `next` is where the following page starts, null on the last. */
export interface PastPage {
  items: HistoryItem[];
  next: string | null;
}

/** The service has no older pages or search (it predates them). */
export class PagingUnsupported extends Error {}

export interface HistoryStats {
  archived: boolean;
  bytes: number;
  files: number;
  prompts: number;
  replies: number;
  truncated: boolean;
  token_usage?: TokenUsage | null;
}

export interface HistoryConversation {
  messages: { role: "user" | "assistant"; text: string; at?: number | null }[];
  total: number;
}

export interface FileEntry {
  name: string;
  path: string;
  is_dir: boolean;
  is_link: boolean;
}

export interface FileListing {
  root: string;
  path: string;
  entries: FileEntry[];
  truncated: boolean;
}

export interface PluginInfo {
  id: string;
  name: string;
  state: "enabled" | "disabled" | "failed" | "incompatible";
  error: string | null;
  description: string;
  version: string;
  ui: string[];
}

export interface StartSettings {
  default_models: Record<string, string | null>;
}
export type StartSettingsPatch = Partial<StartSettings>;

export interface StartSession {
  tool: string;
  name: string;
  work_dir?: string | null;
  model?: string | null;
  prompt?: string | null;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    /** Seconds the service asked to wait before asking again, when it said. */
    readonly retryAfter?: number,
    /** What the service answered as its reason, when that is more than a text. */
    readonly detail?: unknown,
  ) {
    super(message);
  }
}

/** The request never completed. A browser gives no more detail than that. */
export class NetworkError extends Error {}

const enc = encodeURIComponent;

export function fetchHealth(baseUrl: string): Promise<Health> {
  return new ServiceClient(baseUrl, "").get<Health>("/conn/health");
}

/** Sign a new client in with the service token. The service token is good for nothing else. */
export function addClient(baseUrl: string, serviceToken: string, name: string): Promise<ClientToken> {
  return new ServiceClient(baseUrl, serviceToken).request<ClientToken>("POST", "/auth", { name });
}

/** The ways to sign in to a service. No token needed. */
export function fetchLoginMethods(baseUrl: string): Promise<LoginMethod[]> {
  return new ServiceClient(baseUrl, "").get<LoginMethod[]>("/auth/methods");
}

/** A login plugin's public routes, `/api/v3/plugin/{id}/…`, called without a token. */
export function publicPluginClient(baseUrl: string, id: string): PluginClient {
  return new ServiceClient(baseUrl, "").plugin(id);
}

function errorText(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  // /core answers {"detail": {"message": …}}.
  const message = (detail as { message?: unknown } | null)?.message;
  return typeof message === "string" ? message : fallback;
}

function historyItem(p: Schemas["CorePastSession"]): HistoryItem {
  return {
    id: p.id,
    name: p.display_name,
    description: p.description,
    tool: p.tool,
    cwd: p.work_dir,
    project: p.project,
    session_id: p.conversation_id,
    title: p.title,
    created_at: p.started_at,
    ended_at: p.ended_at,
    last_active: p.last_active ?? p.ended_at ?? p.started_at ?? 0,
  };
}

function pluginInfo(p: Schemas["PluginState"]): PluginInfo {
  return {
    id: p.id,
    name: p.name,
    state: p.state as PluginInfo["state"],
    error: p.error ?? null,
    description: p.params.description,
    version: p.params.version,
    ui: p.params.ui,
  };
}

/**
 * One service, addressed by base URL. Nothing here is global, so services stay separate.
 * The token can be a function, read on each request, so a renewed token needs no new client.
 */
export class ServiceClient {
  constructor(
    readonly baseUrl: string,
    private readonly tokenOf: string | (() => string),
  ) {}

  private catalogue: Promise<void> | null = null;

  /** Asks the service to list its CLIs' models again, once per client; never rejects, so a failure keeps the saved catalogue. */
  refreshCatalogueOnce(): Promise<void> {
    this.catalogue ??= this.get("/conn/harnesses?refresh=true").then(() => undefined, () => undefined);
    return this.catalogue;
  }

  /** Settles when this client's first refresh has, or at once when it never asked for one. */
  catalogueReady(): Promise<void> {
    return this.catalogue ?? Promise.resolve();
  }

  get token(): string {
    return typeof this.tokenOf === "function" ? this.tokenOf() : this.tokenOf;
  }

  async request<T>(method: string, path: string, body?: unknown, keepalive = false, signal?: AbortSignal, priority?: "low"): Promise<T> {
    let response: Response;
    const token = this.token;
    try {
      response = await fetch(`${this.baseUrl}/api/v3${path}`, {
        method,
        headers: {
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
          ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
        // So a save made as the page goes away still arrives.
        keepalive,
        signal,
        ...(priority ? { priority } : {}),
      });
    } catch (error) {
      if (signal?.aborted) throw error;
      throw new NetworkError(`Could not reach ${this.baseUrl}`);
    }
    if (!response.ok) {
      const found = await response.json().catch(() => null);
      const wait = Number(response.headers.get("Retry-After"));
      throw new ApiError(response.status, errorText(found?.detail, response.statusText), wait > 0 ? wait : undefined, found?.detail);
    }
    if (response.status === 204) return undefined as T;
    return response.json() as Promise<T>;
  }

  get<T>(path: string): Promise<T> {
    return this.request("GET", path);
  }

  /** Whether a GET would be answered, without taking in what it holds. Throws as `request` does. */
  async probe(path: string, signal: AbortSignal): Promise<void> {
    const token = this.token;
    let response: Response;
    try {
      response = await fetch(`${this.baseUrl}/api/v3${path}`, { headers: token ? { Authorization: `Bearer ${token}` } : {}, signal, priority: "low" });
    } catch (error) {
      if (signal.aborted) throw error;
      throw new NetworkError(`Could not reach ${this.baseUrl}`);
    }
    if (!response.ok) throw new ApiError(response.status, errorText((await response.json().catch(() => null))?.detail, response.statusText));
    void response.body?.cancel();
  }

  private info = () => this.get<Schemas["ConnInfo"]>("/conn/info");

  service = (): Promise<ServiceInfo> => this.info();
  /** 404 from a service older than the route. */
  diagnostics = (signal?: AbortSignal) => this.request<DiagnosticsReport>("GET", "/conn/diagnostics", undefined, false, signal, "low");
  tools = async (): Promise<ToolInfo[]> => (await this.info()).tools;
  renew = () => this.request<ClientToken>("POST", "/auth/renew");
  clients = () => this.get<ClientInfo[]>("/auth/clients");
  revokeClient = (id: string) => this.request<void>("DELETE", `/auth/clients/${enc(id)}`);
  updateInfo = (): Promise<UpdateInfo> => this.get<Schemas["UpdateState"]>("/ops/update");
  versionInfo = async (): Promise<VersionInfo> => (await this.get<Schemas["UpdateState"]>("/ops/update")).version;
  restartService = () => this.request("POST", "/ops/restart");
  stopService = () => this.request("POST", "/ops/stop");
  startUpdate = () => this.request("POST", "/ops/update");
  dirs = (path: string, hidden = false) => this.get<DirListing>(`/ui/dirs?path=${enc(path)}&hidden=${hidden}`);
  files = (id: string, path = "") =>
    this.get<FileListing>(`/plugin/files/list?session=${enc(id)}&source=workdir&path=${enc(path)}`);
  memoryFiles = (id: string, path = "") =>
    this.get<FileListing>(`/plugin/files/list?session=${enc(id)}&source=memory&path=${enc(path)}`);

  /** A project's most recently used past sessions, newest first. */
  pastSessions = async (project: string, signal?: AbortSignal): Promise<HistoryItem[]> => {
    const path = `/core/projects/${enc(project)}/past_sessions?limit=${RECENT_PAST}`;
    const found = await this.request<Schemas["CorePastSession"][]>("GET", path, undefined, false, signal, "low");
    // An older service ignores the limit.
    return found.map(historyItem).sort((a, b) => b.last_active - a.last_active).slice(0, RECENT_PAST);
  };
  /** A page of a project's past sessions, from `cursor`, those whose records match `query`. Throws PagingUnsupported on an older service. */
  pastPage = async (project: string, options: { cursor?: string | null; query?: string; limit?: number }, signal?: AbortSignal): Promise<PastPage> => {
    const params = new URLSearchParams({ limit: String(options.limit ?? RECENT_PAST) });
    if (options.cursor) params.set("cursor", options.cursor);
    if (options.query) params.set("q", options.query);
    try {
      const found = await this.request<Schemas["CorePastPage"]>("GET", `/core/projects/${enc(project)}/past_sessions/page?${params}`, undefined, false, signal, "low");
      return { items: found.items.map(historyItem), next: found.next_cursor ?? null };
    } catch (error) {
      // A service that has the route answers its own 404s with a message; the framework's plain "Not Found" is no route.
      if (error instanceof ApiError && error.status === 404 && error.message === "Not Found") throw new PagingUnsupported();
      throw error;
    }
  };
  /** Names from the records alone. An older service has no such route. */
  pastNames = (ids: string[], signal?: AbortSignal) =>
    this.request<{ id: string; name: string; cwd: string }[]>("GET", `/core/past_names?${ids.map((id) => `id=${enc(id)}`).join("&")}`, undefined, false, signal, "low");

  /** One past session by its ID, with what its transcript holds. */
  pastSession = async (id: string, signal?: AbortSignal): Promise<{ item: HistoryItem; stats: HistoryStats }> => {
    const found = await this.request<Schemas["CorePastSessionDetail"]>("GET", `/core/past_sessions/${enc(id)}`, undefined, false, signal, "low");
    return { item: historyItem(found), stats: found.stats as unknown as HistoryStats };
  };
  historyConversation = (id: string, signal?: AbortSignal) =>
    this.request<HistoryConversation>("GET", `/core/past_sessions/${enc(id)}/conversation`, undefined, false, signal, "low");
  resumeHistory = (id: string) => this.request<Schemas["CoreSession"]>("POST", `/core/past_sessions/${enc(id)}/resume`, {});
  deleteHistory = (id: string) => this.request("DELETE", `/core/past_sessions/${enc(id)}`);

  start = (project: string, body: StartSession) =>
    this.request<Schemas["CoreSession"]>("POST", `/core/projects/${enc(project)}/sessions`, body);
  stop = (id: string) => this.request<Schemas["CoreStopped"]>("POST", `/core/sessions/${enc(id)}/stop`);
  /** Takes a session whose agent isn't running off the list. */
  close = (id: string) => this.request("DELETE", `/ui/sessions/${enc(id)}`);
  rename = (id: string, name: string) => this.request<Schemas["CoreSession"]>("POST", `/core/sessions/${enc(id)}/rename`, { name });
  describe = (id: string, description: string) => this.request("POST", `/ui/sessions/${enc(id)}/description`, { description });

  startModels = async () => {
    await this.catalogueReady();
    return this.get<StartTool[]>("/conn/harnesses");
  };
  startSettings = async (): Promise<StartSettings> => ({ default_models: await this.get<StartSettings["default_models"]>("/conn/default_models") });
  saveStartSettings = async (patch: StartSettingsPatch): Promise<StartSettings> => ({
    default_models: await this.request<StartSettings["default_models"]>("POST", "/conn/default_models", patch.default_models ?? {}),
  });

  plugins = async () => (await this.get<Schemas["PluginState"][]>("/plugin/list")).map(pluginInfo);
  setPluginEnabled = async (id: string, enabled: boolean) =>
    pluginInfo(await this.request<Schemas["PluginState"]>("POST", `/plugin/${enc(id)}/${enabled ? "enable" : "disable"}`));
  /** The project's saved layout as written, or null for none. */
  projectLayout = async (project: string, signal?: AbortSignal) =>
    (await this.request<unknown>("GET", `/ui/layout/project/${enc(project)}`, undefined, false, signal)) ?? null;
  saveProjectLayout = (project: string, layout: unknown, keepalive = false) =>
    this.request<void>("POST", `/ui/layout/project/${enc(project)}`, layout, keepalive);

  /** A client for one plugin's own routes. */
  plugin(id: string): PluginClient {
    const base = `/plugin/${enc(id)}`;
    const at = (path: string) => `${base}${path.startsWith("/") ? path : `/${path}`}`;
    return {
      get: (path, options) => this.request("GET", at(path), undefined, false, options?.signal),
      post: (path, body) => this.request("POST", at(path), body),
      patch: (path, body) => this.request("PATCH", at(path), body),
      delete: (path) => this.request("DELETE", at(path)),
    };
  }

  async socketUrl(path: string, purpose: "events" | "terminal", sessionId?: string, params = "", signal?: AbortSignal): Promise<string> {
    const { ticket } = await this.request<Schemas["Ticket"]>("POST", "/auth/ticket", {
      purpose,
      session_id: sessionId ?? null,
    }, false, signal);
    const base = this.baseUrl.replace(/^http/, "ws");
    return `${base}/api/v3${path}?ticket=${enc(ticket)}${params}`;
  }

  eventsUrl = () => this.socketUrl("/core/events", "events");
  /** `readOnly` watches without typing or resizing. The service makes a plugin's own session read-only anyway. */
  terminalUrl = (id: string, cols: number, rows: number, readOnly = false, signal?: AbortSignal) =>
    this.socketUrl(`/core/sessions/${enc(id)}/terminal`, "terminal", id, `&cols=${cols}&rows=${rows}${readOnly ? "&readonly=true" : ""}`, signal);
}
