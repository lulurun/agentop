import { identity, themeKey, type Identity } from "./grammar";

export type ThemeRecord = Identity & {
  name: string;
  bytes: Uint8Array<ArrayBuffer>;
  importedAt: number;
  confirmed: boolean;
};
export type ThemeLocation = { record: ThemeRecord; candidate: boolean; unchanged?: boolean };
export type ThemeDraft = Pick<ThemeRecord, "id" | "rev" | "name" | "bytes">;
type Stores = { packages: IDBObjectStore; candidates: IDBObjectStore; meta: IDBObjectStore };

type Work<T> = (stores: Stores, done: (result: T) => void, guard: (operation: () => void) => void) => void;

function sameBytes(first: Uint8Array, second: Uint8Array): boolean {
  return first.length === second.length && first.every((byte, index) => byte === second[index]);
}

function mostRecent(records: ThemeRecord[]): ThemeRecord | undefined {
  return records.reduce<ThemeRecord | undefined>((recent, item) => !recent || item.inst > recent.inst ? item : recent, undefined);
}

function installed(records: ThemeRecord[]) {
  return mostRecent(records.filter((record) => record.confirmed)) ?? mostRecent(records);
}

export class ThemeStorage {
  private database?: Promise<IDBDatabase>;
  private queue: Promise<unknown> = Promise.resolve();

  private open() {
    if (!this.database) {
      this.database = new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open("agentop-themes", 1);
        request.onupgradeneeded = () => {
          request.result.createObjectStore("packages", { keyPath: "inst" });
          request.result.createObjectStore("candidates", { keyPath: "id" });
          request.result.createObjectStore("meta");
        };
        request.onerror = () => reject(request.error);
        request.onblocked = () => reject(new Error("Theme database is blocked."));
        request.onsuccess = () => {
          request.result.onversionchange = () => {
            request.result.close();
            this.database = undefined;
          };
          resolve(request.result);
        };
      }).catch((error: unknown) => {
        this.database = undefined;
        throw error;
      });
    }
    return this.database;
  }

  private async transaction<T>(
    mode: IDBTransactionMode,
    run: Work<T>,
  ): Promise<T> {
    const database = await this.open();
    return new Promise<T>((resolve, reject) => {
      const tx = database.transaction(["packages", "candidates", "meta"], mode);
      const stores = {
        packages: tx.objectStore("packages"), candidates: tx.objectStore("candidates"), meta: tx.objectStore("meta"),
      };
      let result: T;
      let failure: unknown;
      tx.oncomplete = () => resolve(result);
      tx.onabort = () => reject(failure ?? tx.error ?? new Error("Theme transaction aborted."));
      const guard = (operation: () => void) => {
        try {
          operation();
        } catch (error) {
          failure = error;
          tx.abort();
        }
      };
      guard(() => run(stores, (value) => { result = value; }, guard));
    });
  }

  private write<T>(run: Work<T>) {
    const job = this.queue.then(() => this.transaction("readwrite", run));
    this.queue = job.catch(() => {});
    return job;
  }

  list(): Promise<ThemeRecord[]> {
    return this.transaction("readonly", ({ packages }, done) => {
      const all = packages.getAll();
      all.onsuccess = () => {
        const records: ThemeRecord[] = all.result;
        const ids = new Set(records.map((record) => record.id));
        done([...ids].flatMap((id) => installed(records.filter((item) => item.id === id)) ?? []));
      };
    });
  }

  getExact(key: string): Promise<ThemeRecord | undefined> {
    const match = /^([^@]+)@([0-9a-f]{16})\.([1-9][0-9]*)$(?![\s\S])/.exec(key);
    if (!match) return Promise.resolve(undefined);
    let record: Identity;
    try {
      record = identity({ id: match[1], rev: match[2], inst: Number(match[3]) });
    } catch {
      return Promise.resolve(undefined);
    }
    if (themeKey(record) !== key) return Promise.resolve(undefined);
    return this.transaction("readonly", ({ packages }, done) => {
      const request = packages.get(record.inst);
      request.onsuccess = () => {
        const found: ThemeRecord | undefined = request.result;
        done(found && themeKey(found) === key ? found : undefined);
      };
    });
  }

  install(draft: ThemeDraft, allowReplace: boolean, canStore: () => boolean): Promise<ThemeLocation | null> {
    return this.write<ThemeLocation | null>(({ packages, candidates, meta }, done, guard) => {
      const all = packages.getAll();
      const counter = meta.get("inst");
      counter.onsuccess = () => guard(() => {
        if (!canStore()) throw new Error("A theme review is already in progress.");
        const records: ThemeRecord[] = all.result.filter((item: ThemeRecord) => item.id === draft.id);
        const current = installed(records);
        if (current && sameBytes(current.bytes, draft.bytes)) {
          done({ record: current, candidate: false, unchanged: true });
          return;
        }
        if (current && !allowReplace) {
          done(null);
          return;
        }
        const inst: number = (counter.result ?? 0) + 1;
        identity({ ...draft, inst });
        const record: ThemeRecord = { ...draft, inst, importedAt: Date.now(), confirmed: false };
        const candidate = records.some((item) => item.confirmed);
        if (!candidate) for (const item of records) packages.delete(item.inst);
        (candidate ? candidates : packages).put(record);
        meta.put(inst, "inst");
        done({ record, candidate });
      });
    });
  }

  promote(location: ThemeLocation, canPromote: () => boolean): Promise<void> {
    const { record, candidate } = location;
    if (!candidate) return Promise.resolve();
    return this.write<void>(({ packages, candidates }, done, guard) => {
      const request = candidates.get(record.id);
      request.onsuccess = () => guard(() => {
        if (!canPromote()) return;
        const found: ThemeRecord | undefined = request.result;
        if (!found || themeKey(found) !== themeKey(record)) throw new Error("Staged theme disappeared.");
        packages.put(found);
        done(undefined);
      });
    });
  }

  mark(record: Identity): Promise<boolean> {
    return this.write<boolean>(({ packages }, done) => {
      const all = packages.getAll();
      all.onsuccess = () => {
        const records: ThemeRecord[] = all.result;
        const found = records.find((item) => themeKey(item) === themeKey(record));
        if (!found) {
          done(false);
          return;
        }
        packages.put({ ...found, confirmed: true });
        for (const item of records) {
          if (item.id === found.id && item.inst < found.inst && item.confirmed) packages.delete(item.inst);
        }
        done(true);
      };
    });
  }

  cleanup(state: () => { pending: boolean; active: string | null }, prior: string | null = null): Promise<void> {
    return this.write<void>(({ packages, candidates }, done, guard) => {
      const all = packages.getAll();
      all.onsuccess = () => guard(() => {
        const { pending, active } = state();
        if (pending) return;
        candidates.clear();
        const records: ThemeRecord[] = all.result;
        const activeRecord = records.find((item) => themeKey(item) === active);
        const proved = activeRecord ?? records.find((item) => themeKey(item) === prior);
        if (proved && !proved.confirmed) {
          proved.confirmed = true;
          packages.put(proved);
        }
        const ids = new Set(records.map((item) => item.id));
        for (const id of ids) {
          const revisions = records.filter((item) => item.id === id);
          const keep = proved?.id === id ? proved : installed(revisions);
          for (const item of revisions) if (item !== keep) packages.delete(item.inst);
        }
        done(undefined);
      });
    });
  }

  remove(id: string, canRemove: () => boolean): Promise<void> {
    return this.write<void>(({ packages, candidates }, done, guard) => {
      const all = packages.getAll();
      all.onsuccess = () => guard(() => {
        if (!canRemove()) throw new Error("Choose another theme before removing this one.");
        for (const record of all.result as ThemeRecord[]) if (record.id === id) packages.delete(record.inst);
        candidates.delete(id);
        done(undefined);
      });
    });
  }
}
