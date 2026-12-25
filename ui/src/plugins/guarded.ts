const reported = new Set<string>();

/** Call into a plugin's own code from the core: a throw logs once and gives the fallback, so the core's own drawing goes on. */
export function guarded<T>(plugin: string, what: string, run: () => T, fallback: T): T {
  try {
    return run();
  } catch (error) {
    const key = `${plugin}/${what}`;
    if (!reported.has(key)) {
      reported.add(key);
      console.error(`Plugin ${plugin}: ${what} failed`, error);
    }
    return fallback;
  }
}
