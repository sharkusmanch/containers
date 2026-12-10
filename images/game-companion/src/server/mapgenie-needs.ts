/**
 * What a guide says each collectible achievement needs: its Collectibles page's Filters for
 * Achievements table, read the way the guides' progress skill reads it, and the Map Genie
 * filters each row counts. Pure functions: nothing here fetches.
 */
import type { MapGenieNeedFilter, MapGenieNeedView } from "../shared/types.js";
import { headingOf, lines } from "./guide-pages.js";
import type { MapProgress } from "./mapgenie-parse.js";

export type NeedScope = MapGenieNeedView["scope"];

/** One row of the table that the map can count (an `n/a` row is never one). */
export interface NeedRow {
  achievement: string;
  scope: NeedScope;
  /** The Needs cell as plain text, at most 120 characters. */
  needs: string;
  /** The count when Needs is a plain count (see `plainCount`); else null. */
  count: number | null;
  /** The Map Genie filter cell as plain text: prose that names filters. */
  filterCell: string;
}

/** A guide's table: its rows, or why there are none (no page with the heading, or no table). */
export type NeedsTable = { ok: true; rows: NeedRow[] } | { ok: false; reason: "page" | "table" };

/** A filter by its map titles. */
export interface FilterName {
  group: string;
  filter: string;
}

const HEADING = /^filters for achievements$/i;
const NEEDS_MAX = 120;
const SCOPE_100 = /^100%\s*:\s*/;
const NOT_COUNTED = /^n\/a\b/i;
// `[text](url)`, the url holding at most one level of parentheses: linear on any cell.
const LINK = /\[([^[\]]*)\]\((?:[^()]|\([^()]*\))*\)/g;
const ESCAPE = /\\([!-/:-@[-`{-~])/g;
const SEPARATOR = /^\s*:?-+:?\s*$/;

/**
 * Needs that is not one marker per item: sets, one of each kind, N different wins. Checked in
 * the Achievement cell as well, so "Relic Sets Completed | 4 of 6" is not a plain count either.
 */
const NOT_PLAIN = /\b(?:sets?|different|each|every|one\s+of|kinds?|types?)\b/i;
/** A whole number at the start, with or without thousands commas, then a space or the end. */
const LEADING_COUNT = /^(\d{1,3}(?:,\d{3})+|\d+)(?=\s|$)/;
/** A number standing on its own (not inside a word such as `Q5`). */
const NUMBER = /(?<![\p{L}\p{N}.,])\d[\d,]*/gu;
/** What may come right before a second number in a plain count: `of`, `of the`, `of all`. */
const OF = /\bof\s+(?:all\s+)?(?:the\s+)?$/i;

const SETS = /\bsets?\b/i;
/** In the Achievement cell only the plural counts: "Card Sets Found", not "Set Sail". */
const SETS_NAME = /\bsets\b/i;

/**
 * How many sets a sets row asks for: Needs speaks of a set or sets, or the Achievement cell of
 * sets, and Needs starts with a whole number of at least 2 (`15 of the 18 sets`,
 * `3 complete card sets`, `Relic Sets Completed | 4 of 6`). Null for a plain count and for
 * anything else. `resolveNeeds` turns it into a marker count only when the
 * row's sets (its filters, one filter per set) number exactly this many.
 */
export function setCount(achievement: string, needs: string): number | null {
  if (plainCount(achievement, needs) !== null) return null;
  if (!SETS_NAME.test(achievement) && !SETS.test(needs)) return null;
  const m = LEADING_COUNT.exec(needs.trim());
  if (!m) return null;
  const count = Number((m[1] as string).replace(/,/g, ""));
  // One set is never counted: a single filter that holds every set would read as all of them.
  return Number.isSafeInteger(count) && count > 1 ? count : null;
}

/**
 * The count a Needs cell asks for, when it is a plain count of the row's markers:
 *
 * - the cell starts with a whole number (`40 of the 50 chests`, `1,250 coins`);
 * - neither cell speaks of sets, one of each, N different, every, kinds or types;
 * - the main clause (before any `(`, `;` or `:`) has no other number except after `of`, so
 *   `150 coins, 90 gems` (several counts) is not one.
 *
 * Anything else is null: no number is better than a wrong one.
 */
export function plainCount(achievement: string, needs: string): number | null {
  if (NOT_PLAIN.test(achievement) || NOT_PLAIN.test(needs)) return null;
  const text = needs.trim();
  const m = LEADING_COUNT.exec(text);
  if (!m) return null;
  const main = text.split(/[(;:]/)[0] as string;
  for (const other of [...main.matchAll(NUMBER)].slice(1)) {
    if (!OF.test(main.slice(0, other.index))) return null;
  }
  const count = Number((m[1] as string).replace(/,/g, ""));
  return Number.isSafeInteger(count) && count > 0 ? count : null;
}

/** A table cell as the wiki shows it: link text, no bold, code marks or escapes, one-spaced. */
function plain(cell: string): string {
  return cell
    .replace(/<br\s*\/?>/gi, " ")
    .replace(LINK, "$1")
    .replace(/\*\*|__|`/g, "")
    .replace(ESCAPE, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

const isHigh = (code: number): boolean => code >= 0xd800 && code <= 0xdbff;

/** At most `max` characters, ending in an ellipsis when cut; never ends on half a pair. */
function cut(text: string, max: number): string {
  if (text.length <= max) return text;
  let end = max - 1;
  if (isHigh(text.charCodeAt(end - 1))) end -= 1;
  return `${text.slice(0, end)}…`;
}

/** A table line's cells, split on pipes that are not escaped; null for a line that is no row. */
function cells(line: string): string[] | null {
  const text = line.trim();
  if (!text.startsWith("|")) return null;
  const out: string[] = [];
  let cell = "";
  for (let i = 1; i < text.length; i += 1) {
    const ch = text[i] as string;
    if (ch === "\\" && text[i + 1] === "|") {
      cell += "|";
      i += 1;
    } else if (ch === "|") {
      out.push(cell);
      cell = "";
    } else {
      cell += ch;
    }
  }
  // A row may leave out its closing pipe.
  if (cell.trim() !== "") out.push(cell);
  return out;
}

interface Columns {
  achievement: number;
  needs: number;
  filters: number;
  onMap: number;
  verdict: number | null;
}

/** The columns by their header names, in any order; null when one of the four is missing. */
function columnsOf(header: string[]): Columns | null {
  const names = header.map((c) => plain(c).toLowerCase());
  const at = (test: (name: string) => boolean): number | null => {
    const i = names.findIndex(test);
    return i === -1 ? null : i;
  };
  const achievement = at((n) => n === "achievement");
  const needs = at((n) => n === "needs");
  const filters = at((n) => n.startsWith("map genie filter"));
  const onMap = at((n) => n === "on the map");
  if (achievement === null || needs === null || filters === null || onMap === null) return null;
  return { achievement, needs, filters, onMap, verdict: at((n) => n === "verdict") };
}

/** The lines of the section under the first Filters for Achievements heading; null with none. */
function section(texts: readonly string[]): string[] | null {
  for (const text of texts) {
    const all = lines(text);
    for (let start = 0; start < all.length; start += 1) {
      const heading = headingOf(all[start] as string);
      if (!heading || !HEADING.test(heading.text ?? "")) continue;
      const rest = all.slice(start + 1);
      const end = rest.findIndex((l) => {
        const h = headingOf(l);
        return h !== undefined && h.level <= heading.level;
      });
      return end === -1 ? rest : rest.slice(0, end);
    }
  }
  return null;
}

/**
 * The rows of the Filters for Achievements table on the first of the pages (in tree order) that
 * has that heading: the first table in its section, its columns found by name. Rows whose `On
 * the map` cell (or `Verdict`, when there is one) starts `n/a` are left out, since the map cannot
 * count them, and so is a second row for the same achievement and scope.
 */
export function parseNeedsTable(texts: readonly string[]): NeedsTable {
  const body = section(texts);
  if (body === null) return { ok: false, reason: "page" };
  const first = body.findIndex((l) => cells(l) !== null);
  const header = first === -1 ? null : cells(body[first] as string);
  const rule = first === -1 ? null : cells(body[first + 1] ?? "");
  const cols = header && columnsOf(header);
  if (!cols || !rule || !rule.every((c) => SEPARATOR.test(c))) {
    return { ok: false, reason: "table" };
  }

  const rows: NeedRow[] = [];
  const seen = new Set<string>();
  const widest = Math.max(cols.achievement, cols.needs, cols.filters, cols.onMap);
  for (const line of body.slice(first + 2)) {
    const row = cells(line);
    if (row === null) break;
    if (row.length <= widest) continue;
    const cell = (i: number): string => plain(row[i] ?? "");
    if (NOT_COUNTED.test(cell(cols.onMap))) continue;
    if (cols.verdict !== null && NOT_COUNTED.test(cell(cols.verdict))) continue;
    const name = cell(cols.achievement);
    const scope: NeedScope = SCOPE_100.test(name) ? "100%" : "achievement";
    const achievement = name.replace(SCOPE_100, "");
    if (achievement === "") continue;
    const key = JSON.stringify([scope, achievement]);
    if (seen.has(key)) continue;
    seen.add(key);
    const needs = cell(cols.needs);
    rows.push({
      achievement,
      scope,
      needs: cut(needs, NEEDS_MAX),
      count: plainCount(achievement, needs),
      filterCell: cell(cols.filters),
    });
  }
  return { ok: true, rows };
}

/** For matching only: straight quotes, one-spaced, composed. */
const norm = (text: string): string =>
  text
    .normalize("NFC")
    // Written with escapes on purpose: curly single quotes and the modifier apostrophe, then
    // curly double quotes.
    .replace(/[\u2018\u2019\u02bc]/g, "'")
    .replace(/[\u201c\u201d]/g, '"')
    .replace(/\s+/g, " ")
    .trim();

const WORD = /[\p{L}\p{N}]/u;
const MASK = "\u0000";
// None, n/a, or nothing but dashes (hyphen, en and em dash).
const NO_FILTERS = /^(?:none|n\/a)\b|^[-\u2013\u2014]*$/i;
const FILTERS_AFTER = /^\s+filters\b/i;
const FILTERS_BEFORE = /\bfilters\s+(?:under|in|of|from)\s+(?:the\s+)?$/i;
/** The group the map page lists a filter under when it names none: no group to name. */
const NO_GROUP = "(no group)";

/** Where `phrase` stands in `text` as a whole phrase: not inside a longer word on either side. */
function phrasesAt(text: string, phrase: string): number[] {
  const out: number[] = [];
  const wordStart = WORD.test(phrase.charAt(0));
  const wordEnd = WORD.test(phrase.charAt(phrase.length - 1));
  for (let at = text.indexOf(phrase); at !== -1; at = text.indexOf(phrase, at + 1)) {
    if (wordStart && at > 0 && WORD.test(text.charAt(at - 1))) continue;
    const after = at + phrase.length;
    if (wordEnd && after < text.length && WORD.test(text.charAt(after))) continue;
    out.push(at);
  }
  return out;
}

const mask = (text: string, at: number, length: number): string =>
  text.slice(0, at) + MASK.repeat(length) + text.slice(at + length);

const byLength = (a: string, b: string): number =>
  b.length - a.length || (a < b ? -1 : a > b ? 1 : 0);

const compare = (a: string, b: string): number => (a < b ? -1 : a > b ? 1 : 0);

/**
 * The game's filters a Map Genie filter cell names. A group named with the word "filters" ("the
 * nine Crew filters", "the card filters under Trading Cards") is every filter of that group;
 * then filter names match as exact whole phrases, longest first, each match masked so that `Chest`
 * is not found again inside `Big Chest`. Other prose is ignored. `None` or `n/a` names nothing.
 * Sorted by group, then filter.
 */
export function resolveFilters(cell: string, known: readonly FilterName[]): FilterName[] {
  let text = norm(cell);
  if (NO_FILTERS.test(text)) return [];
  const picked = new Map<string, FilterName>();
  const pick = (f: FilterName): void => {
    picked.set(JSON.stringify([f.group, f.filter]), { group: f.group, filter: f.filter });
  };

  const groups = [...new Set(known.map((f) => f.group))].filter((g) => g !== NO_GROUP);
  for (const group of groups.sort((a, b) => byLength(norm(a), norm(b)))) {
    const phrase = norm(group);
    if (phrase === "") continue;
    for (const at of phrasesAt(text, phrase)) {
      const named =
        FILTERS_AFTER.test(text.slice(at + phrase.length)) ||
        FILTERS_BEFORE.test(text.slice(0, at));
      if (!named) continue;
      for (const f of known) if (f.group === group) pick(f);
      text = mask(text, at, phrase.length);
    }
  }

  const names = [...new Set(known.map((f) => f.filter))];
  for (const name of names.sort((a, b) => byLength(norm(a), norm(b)))) {
    const phrase = norm(name);
    if (phrase === "") continue;
    const found = phrasesAt(text, phrase);
    for (const at of found) text = mask(text, at, phrase.length);
    if (found.length > 0) for (const f of known) if (f.filter === name) pick(f);
  }

  return [...picked.values()].sort(
    (a, b) => compare(a.group, b.group) || compare(a.filter, b.filter),
  );
}

/**
 * The rows against what the game's last read holds. A row counts each filter it names on every
 * map read that has it, withheld (Pro-only) filters included. `need` is the row's plain count,
 * kept only when the row names at least one filter whose markers, summed over those maps, can
 * hold it: a count of other things (titles ticked in the guide) is no count of the markers.
 *
 * A sets row (`setCount`) whose filters are one per set is counted in markers instead. When the
 * game has a preset (any filter on any map in it), the row keeps only its filters in the preset,
 * so a preset that leaves out the sets to skip says which sets count; without one it keeps all it
 * names. When the kept filters number exactly the sets asked for, `need` is all their markers and
 * `filters` lists only them. Otherwise the row is left as any other: all its filters, no number.
 *
 * `shared` is a guide that links several Map Genie games: a row is then this game's only when it
 * names one of this game's filters.
 */
export function resolveNeeds(
  rows: readonly NeedRow[],
  maps: readonly MapProgress[],
  shared: boolean,
): MapGenieNeedView[] {
  /** Group and filter → map → its markers there. */
  const markers = new Map<string, Map<string, number>>();
  const known: FilterName[] = [];
  const add = (map: string, f: FilterName, count: number): void => {
    const key = JSON.stringify([f.group, f.filter]);
    let perMap = markers.get(key);
    if (!perMap) {
      markers.set(key, (perMap = new Map<string, number>()));
      known.push({ group: f.group, filter: f.filter });
    }
    perMap.set(map, (perMap.get(map) ?? 0) + count);
  };
  for (const m of maps) {
    for (const f of m.filters) add(m.map, f, f.total);
    for (const w of m.withheld) add(m.map, w, w.count);
  }

  /** Group and filter of each filter in the game's preset, on any map. */
  const preset = new Set<string>();
  for (const m of maps) {
    for (const f of m.filters) if (f.inPreset) preset.add(JSON.stringify([f.group, f.filter]));
  }
  const collect = (
    named: readonly FilterName[],
  ): { filters: MapGenieNeedFilter[]; total: number } => {
    const filters: MapGenieNeedFilter[] = [];
    let total = 0;
    for (const f of named) {
      for (const [map, count] of markers.get(JSON.stringify([f.group, f.filter])) ?? []) {
        filters.push({ map, group: f.group, filter: f.filter });
        total += count;
      }
    }
    filters.sort(
      (a, b) => compare(a.map, b.map) || compare(a.group, b.group) || compare(a.filter, b.filter),
    );
    return { filters, total };
  };

  const out: MapGenieNeedView[] = [];
  for (const row of rows) {
    const named = resolveFilters(row.filterCell, known);
    if (shared && named.length === 0) continue;
    let { filters, total } = collect(named);
    let need = row.count !== null && filters.length > 0 && row.count <= total ? row.count : null;
    const sets = row.count === null ? setCount(row.achievement, row.needs) : null;
    if (sets !== null) {
      const kept =
        preset.size > 0
          ? named.filter((f) => preset.has(JSON.stringify([f.group, f.filter])))
          : named;
      const counted = collect(kept);
      if (kept.length === sets && counted.total > 0) {
        ({ filters, total } = counted);
        need = total;
      }
    }
    out.push({
      achievement: row.achievement,
      scope: row.scope,
      needs: row.needs,
      need,
      filters,
    });
  }
  return out;
}
