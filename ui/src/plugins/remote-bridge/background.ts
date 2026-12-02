import { ApiError, type ServiceClient } from "../../api/client";
import { bridgePost } from "../../api/bridgeTransport";

type Work = { request_id: string; payload: Record<string, unknown> };
export type Prepare = (payload: Work["payload"], signal: AbortSignal) => Promise<(signal: AbortSignal) => Promise<void>>;

const PLUGIN = "remote-bridge";
const POLL_MS = 2_000;

async function process(
  post: <T>(path: string, body?: object) => Promise<T>, work: Work, signal: AbortSignal, prepare?: Prepare,
) {
  const request = `requests/${encodeURIComponent(work.request_id)}`;
  let deliver: Awaited<ReturnType<Prepare>> | undefined;
  try {
    deliver = await prepare?.(work.payload, signal);
  } catch {
    await post(`${request}/receipt`, { status: "failed", reason: "preparation_failed" });
    return;
  }
  if (!deliver) {
    await post(`${request}/receipt`, { status: "failed", reason: "operation_unavailable" });
    return;
  }
  const { granted } = await post<{ granted: boolean }>(`${request}/dispatch`);
  if (!granted) return;
  signal.throwIfAborted();
  try {
    await deliver(signal);
  } catch {
    await post(`${request}/receipt`, { status: "unknown", reason: "dispatch_unconfirmed" });
    return;
  }
  await post(`${request}/receipt`, { status: "submitted", reason: "submitted" });
}

export class BridgeBackground {
  private readonly workers = new Map<string, () => void>();

  constructor(private readonly prepare?: Prepare) {}

  attach(connection: string, client: ServiceClient, session: string, proof: string) {
    const key = JSON.stringify([connection, client.baseUrl, session]);
    if (this.workers.has(key)) return;
    const controller = new AbortController();
    const { signal } = controller;
    const base = `plugins/${PLUGIN}/sessions/${encodeURIComponent(session)}`;
    let capability: string | undefined;
    const stop = () => {
      controller.abort();
      if (capability && client.token) {
        void bridgePost(client, `${base}/release`, { capability }, undefined, true).catch(() => {});
      }
    };

    const run = async () => {
      ({ capability } = await bridgePost<{ capability: string }>(client, `${base}/attach`, { proof }, signal));
      const post = <T>(path: string, body: object = {}) =>
        bridgePost<T>(client, `${base}/${path}`, { capability, ...body }, signal);
      let timer: ReturnType<typeof setTimeout> | undefined;
      let processing = false;
      const poll = async () => {
        if (signal.aborted || !client.token) {
          stop();
          return;
        }
        try {
          if (processing) {
            await post("heartbeat");
          } else {
            const work = await post<Work | null>("claim");
            if (work) {
              processing = true;
              void process(post, work, signal, this.prepare).catch(() => {}).finally(() => { processing = false; });
            }
          }
        } catch (error) {
          if (error instanceof ApiError && [401, 403, 404, 410].includes(error.status)) stop();
        }
        if (!signal.aborted) timer = setTimeout(() => void poll(), POLL_MS);
      };
      await new Promise<void>((resolve) => {
        if (signal.aborted) return resolve();
        signal.addEventListener("abort", () => {
          clearTimeout(timer);
          resolve();
        }, { once: true });
        void poll();
      });
    };

    this.workers.set(key, stop);
    void run().catch(() => {}).finally(() => {
      this.workers.delete(key);
    });
  }

  close() {
    for (const stop of this.workers.values()) stop();
  }
}

export const remoteBridge = new BridgeBackground();
if (typeof window !== "undefined") window.addEventListener("pagehide", () => remoteBridge.close());
