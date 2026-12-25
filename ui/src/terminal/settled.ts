/** Whether the terminals on the page have connected, for work that must not get in their way. */
const connecting = new Set<object>();
const waiting = new Set<() => void>();
/** A terminal that hangs holds nothing back for longer than this. */
const LONGEST_WAIT_MS = 10_000;

function check(): void {
  if (connecting.size === 0) for (const go of [...waiting]) go();
}

/** A terminal is connecting, until the returned function is called. */
export function holdBack(): () => void {
  const held = {};
  connecting.add(held);
  return () => {
    connecting.delete(held);
    check();
  };
}

/** Resolves once no terminal is connecting; rejects if `signal` aborts first. */
export function terminalsSettled(signal: AbortSignal): Promise<void> {
  if (signal.aborted) return Promise.reject(signal.reason);
  if (connecting.size === 0) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const done = () => {
      clearTimeout(late);
      waiting.delete(go);
      signal.removeEventListener("abort", stop);
    };
    const go = () => (done(), resolve());
    const stop = () => (done(), reject(signal.reason));
    const late = setTimeout(go, LONGEST_WAIT_MS);
    waiting.add(go);
    signal.addEventListener("abort", stop);
  });
}
