import { connectionName, hasLiveToken, type Connection } from "./connections";
import type { AppState, LinkState } from "./store";

const hostOf = (url: string) => {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
};

/** What each service is called here; those which share a name get their address too, whole if its host is the same. */
export function serviceNames(state: Pick<AppState, "connections" | "connectionViews">): Record<string, string> {
  const named = state.connections.map((c) => {
    const link = state.connectionViews.get(c.id)?.link;
    return { id: c.id, url: c.url, name: connectionName(c, link && "service" in link ? link.service.name : undefined) };
  });
  return Object.fromEntries(named.map(({ id, url, name }) => {
    const same = named.filter((other) => other.name === name);
    if (same.length === 1) return [id, name];
    const alike = same.filter((other) => hostOf(other.url) === hostOf(url));
    if (alike.length === 1) return [id, `${name} (${hostOf(url)})`];
    const twins = alike.filter((other) => other.url === url);
    return [id, `${name} (${url}${twins.length > 1 ? `, saved ${twins.findIndex((other) => other.id === id) + 1} of ${twins.length}` : ""})`];
  }));
}

/** How a service stands, in words; empty when connected. */
export function linkWords(connection: Connection, link: LinkState | undefined): string {
  if (link?.state === "connected") return "";
  if (link?.state === "reconnecting") return "reconnecting";
  if (link?.state === "failed") {
    switch (link.failure.kind) {
      case "unreachable": return "can't be reached";
      case "stopped": return "stopped";
      case "not_agentop": return "not an agentop service";
      case "rate_limited": return "refused for now";
      default: return "signed out";
    }
  }
  return hasLiveToken(connection) || connection.serviceToken ? "not connected yet" : "signed out";
}
