import { connectionName } from "./connections";
import type { AppState } from "./store";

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
