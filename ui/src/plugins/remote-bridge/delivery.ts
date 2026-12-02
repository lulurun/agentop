import { ApiError, ServiceClient, type Session } from "../../api/client";
import { bridgeBase, bridgeGet, bridgePost } from "../../api/bridgeTransport";
import { connectionName, hasLiveToken, type Connection } from "../../connections";
import type { Prepare, Receipt, Target } from "./background";

const MAX_CHARS = 100_000;
const MAX_LABEL = 256;
const DELIVERY_TIMEOUT_MS = 30_000;

function failed(reason: string, target?: Target, matches?: string[]): Receipt {
  return { status: "failed", reason, target, matches };
}

function label(text: unknown): text is string {
  return typeof text === "string" && text.length > 0 && [...text].length <= MAX_LABEL;
}

function validText(text: unknown): text is string {
  return typeof text === "string" && !!text.trim() && [...text].length <= MAX_CHARS
    && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\ud800-\udfff]|\r(?!\n)/u.test(text);
}

function writable(session: Session): session is Session & { pid: number; created_at: number } {
  return session.status === "running" && session.managed && !session.readonly && !!session.tmux
    && Number.isInteger(session.pid) && typeof session.created_at === "number"
    && (session.project == null || label(session.project)) && label(session.id) && label(session.display_name);
}

function sessionProject(session: Session) {
  return session.project ?? (session.managed ? "default" : null);
}

function identity(session: Session) {
  return { project: sessionProject(session) ?? "default", name: session.display_name, session: session.id };
}

const roleFailures = new Set(["project_not_found", "no_coordinator", "default_has_no_coordinator", "ambiguous_target"]);
const sendFailures = new Set(["stale_target", "destination_signed_out"]);

export function prepareRemote(connections: () => Connection[]): Prepare {
  return async (payload, signal) => {
    const { operation, connection, session, scope, project, text } = payload;
    const listing = operation === "list";
    if (!listing && operation !== "send") return failed("operation_unavailable");
    const saved = connections().filter((entry) => !entry.isHome || entry.clientId || entry.token);
    if (listing && connection === undefined) {
      const names = saved.map((entry) => connectionName(entry));
      if (names.length > 512 || !names.every(label)) return failed("result_too_large");
      return { status: "listed", reason: "listed", inventory: { connections: names.sort() } };
    }
    if (!label(connection)) return failed("invalid_payload");

    const matches = saved.filter((entry) => connectionName(entry) === connection);
    const target = { connection };
    if (matches.length !== 1) return failed(matches.length ? "ambiguous_connection" : "connection_not_found", target);

    const { id, url, clientId } = matches[0];
    const current = () => {
      const named = connections().filter((entry) => connectionName(entry) === connection);
      const entry = named[0];
      return named.length === 1 && entry.id === id && entry.url === url && entry.clientId === clientId ? entry : undefined;
    };
    const client = new ServiceClient(url, () => {
      const entry = current();
      return entry && hasLiveToken(entry) ? entry.token : "";
    });
    if (!client.token) return failed("destination_signed_out", target);
    try {
      bridgeBase(url);
    } catch {
      return failed("destination_transport", target);
    }

    const byProject = project !== undefined;
    if (!listing && (!validText(text) || (byProject
      ? !label(project) || session !== undefined || scope !== undefined
      : !label(session) || (scope != null && !label(scope))))) return failed("invalid_payload", target);

    let selected: Session;
    let roleSession: string | undefined;
    try {
      if (listing) {
        const [sessions, projects] = await Promise.all([
          bridgeGet<Session[]>(client, "sessions", signal),
          bridgeGet<{ name: string }[]>(client, "projects", signal),
        ]);
        const visible = sessions.filter(writable).map(identity);
        const names = projects.map(({ name }) => name);
        if (visible.length > 1024 || names.length > 512 || !names.every(label)) return failed("result_too_large", target);
        return { status: "listed", reason: "listed", target, inventory: { projects: names.sort(), sessions: visible } };
      }
      if (byProject) {
        const role = await bridgeGet<{ status: string; reason?: string; session?: string }>(
          client, `projects/${encodeURIComponent(project as string)}/prompt-target`, signal,
        );
        if (role.status === "rejected" && role.reason && roleFailures.has(role.reason)) {
          return failed(role.reason, { ...target, project: project as string });
        }
        if (role.status !== "resolved" || !label(role.session)) return failed("destination_unavailable", target);
        roleSession = role.session;
        selected = await bridgeGet<Session>(client, `sessions/${encodeURIComponent(roleSession)}`, signal);
        if (selected.id !== role.session || selected.project !== project) return failed("stale_target", target);
      } else {
        const sessions = await bridgeGet<Session[]>(client, "sessions", signal);
        const found = sessions.filter((row) => (scope == null || sessionProject(row) === scope)
          && (row.id === session || row.display_name === session));
        if (found.length !== 1) {
          return failed(found.length ? "ambiguous_target" : "target_not_found", target,
            found.slice(0, 20).map((row) => `${sessionProject(row) ?? "(no project)"}/${row.display_name} (${row.id})`).filter(label));
        }
        selected = found[0];
      }
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) return failed("destination_signed_out", target);
      if (roleSession && error instanceof ApiError && error.status === 404) {
        return failed("stale_target", { ...target, project: project as string });
      }
      return failed("destination_unavailable", target);
    }

    if (!writable(selected)) {
      return failed("target_not_writable", {
        ...target,
        project: label(selected.project) ? selected.project : undefined,
        session: label(selected.id) ? selected.id : undefined,
        name: label(selected.display_name) ? selected.display_name : undefined,
      });
    }
    const resolved = { ...target, ...identity(selected) };
    const body = { project: resolved.project, pid: selected.pid, created_at: selected.created_at,
      name: selected.display_name, route: byProject ? "project" : "session", text };
    return {
      target: resolved,
      async submit(signal, requestId): Promise<Receipt> {
        if (!current()) return failed("stale_target");
        if (!client.token) return failed("destination_signed_out");
        try {
          const response = await bridgePost<{ status: string; reason?: string }>(
            client, `sessions/${encodeURIComponent(resolved.session)}/submit-prompt/${encodeURIComponent(requestId)}`,
            body, signal, { timeoutMs: DELIVERY_TIMEOUT_MS },
          );
          if (response.status === "submitted") return { status: "submitted", reason: "submitted" };
          if (response.status === "rejected" && response.reason && sendFailures.has(response.reason)) {
            return failed(response.reason);
          }
        } catch (error) {
          if (error instanceof ApiError && error.status === 401) return failed("destination_signed_out");
        }
        return { status: "unknown", reason: "dispatch_unconfirmed" };
      },
    };
  };
}
