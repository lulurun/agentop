/** The palette's search: how text is compared, how entries are ordered, and how a list on screen keeps its order. */

/**
 * Case, accents, full and half width, and hiragana and katakana are the same. Only Latin marks are dropped:
 * a kana's voicing mark makes it another letter.
 */
export function fold(text: string): string {
  if (/^[\x20-\x7e]*$/.test(text)) return text.toLowerCase();
  return text.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").normalize("NFC").toLowerCase()
    .replace(/[\u30a1-\u30f6]/g, (kana) => String.fromCharCode(kana.charCodeAt(0) - 0x60));
}

export interface Indexed<T> {
  entry: T;
  name: string;
  /** Everything else it can be found by. */
  rest: string;
  /** Its place among equals: a recently chosen one first, then its kind. */
  order: number;
}

const EXACT = 0, PREFIX = 1, WORD = 2, INSIDE = 3, BESIDE = 4, INSIDE_BESIDE = 5, NONE = -1;
const LETTER = /[\p{L}\p{N}]/u;

function found(name: string, word: string): number {
  const at = name.indexOf(word);
  if (at < 0) return NONE;
  if (at === 0) return name.length === word.length ? EXACT : PREFIX;
  for (let i = at; i >= 0; i = name.indexOf(word, i + 1)) if (!LETTER.test(name[i - 1])) return WORD;
  return INSIDE;
}

function beside(rest: string, word: string): number {
  const at = found(rest, word);
  return at === NONE ? NONE : at === INSIDE ? INSIDE_BESIDE : BESIDE;
}

/** Lower is better, -1 for no match: the whole query in the name first, then every word of it, in the name or beside it. */
export function score(item: Pick<Indexed<unknown>, "name" | "rest">, query: string, words: string[]): number {
  const whole = found(item.name, query);
  if (whole !== NONE) return whole;
  if (words.length < 2) return beside(item.rest, query);
  let sum = INSIDE_BESIDE + 1;
  for (const word of words) {
    const named = found(item.name, word);
    const part = named === NONE ? beside(item.rest, word) : named;
    if (part === NONE) return NONE;
    sum += part;
  }
  return sum;
}

/** The entries that match, best first; with nothing typed, all of them in their own order. */
export function rank<T>(items: Indexed<T>[], typed: string): T[] {
  const query = fold(typed).trim().replace(/\s+/g, " ");
  const words = query.split(" ");
  const matches: { item: Indexed<T>; score: number; at: number }[] = [];
  items.forEach((item, at) => {
    const points = query ? score(item, query, words) : 0;
    if (points !== NONE) matches.push({ item, score: points, at });
  });
  matches.sort((a, b) => a.score - b.score || a.item.order - b.item.order || (query ? a.item.name.length - b.item.name.length : 0) || a.at - b.at);
  return matches.map((m) => m.item.entry);
}

export interface Row<T> {
  /** As last seen: kept when it goes, so its row stays. */
  entry: T;
  /** What its `stamp` was when it was listed. */
  stamp: string;
  gone: boolean;
}

interface Bound {
  id: string;
  stamp?: string;
}

/**
 * The rows for the same query after something changed: each stays where it is, one that went away too, and
 * new ones come after them, so nothing moves under the person.
 */
export function keepRows<T extends Bound>(before: Row<T>[], ranked: T[], all: ReadonlyMap<string, T>, limit: number): Row<T>[] {
  const known = new Set(before.map((row) => row.entry.id));
  const kept = before.map((row) => {
    const now = all.get(row.entry.id);
    if (!now) return row.gone ? row : { ...row, gone: true };
    return now === row.entry && !row.gone ? row : { ...row, entry: now, gone: false };
  });
  const more = ranked.filter((entry) => !known.has(entry.id)).slice(0, Math.max(0, limit - kept.length));
  return more.length ? [...kept, ...newRows(more, more.length)] : kept;
}

export function newRows<T extends Bound>(ranked: T[], limit: number): Row<T>[] {
  return ranked.slice(0, limit).map((entry) => ({ entry, stamp: entry.stamp ?? "", gone: false }));
}
