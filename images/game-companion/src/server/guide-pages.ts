import type {
  FindMatch,
  FindResponse,
  GuideMarksResponse,
  GuideProgressResponse,
  GuideWhereResponse,
  PageProgress,
  WhereMatch,
} from "../shared/types.js";
import type { PageRef } from "./guide-index.js";

export interface PageText {
  id: string;
  title: string;
  url: string;
  text: string;
}

const DEFAULT_LIMIT = 20;
const SNIPPET_MAX = 160;

// The patterns below are written to run in linear time on any line: every quantified group
// is delimited by a character it cannot contain, so a long run of brackets or parentheses
// from a page cannot make a match backtrack across the line.
const HEADING = /^ {0,3}(#{1,6})(?:[ \t]+(.*))?$/s;
// Quote marks, then one list marker (bullet or number) and an optional checkbox.
const LEADING_MARKERS = /^[ \t]*(?:>[ \t]*)*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+(?:\[[ xX]\][ \t]+)?)?/;
// `[text](url)`, where the url may hold one level of parentheses.
const LINK = /\[([^[\]]*)\]\((?:[^()]|\([^()]*\))*\)/g;
const EMPHASIS_AND_CODE = /\*\*|__|`/g;
// `![alt](url)`, delimited like LINK.
const IMAGE = /!\[[^[\]]*\]\((?:[^()]|\([^()]*\))*\)/g;
// One pass over what is left: a backslash escape, a backtick, or a run of emphasis/strike marks.
const MARKS = /\\([!-/:-@[-`{-~])|`|[*_~]+/g;
// A heading line is read up to this many characters; the rest could never reach the 160-character cap.
const HEADING_READ_MAX = 500;

const CHECKBOX_LINE = /^[ \t]*[-*][ \t]+\[([ xX])\]/;
const WARNING_SIGN = "⚠";
const BOLD_SPAN = /\*\*(.+?)\*\*/;
const LEADING_SIGNS = /^(?:\s|\u26A0\uFE0F?)+/;

/** A name as the guide shows it: no leading warning sign, link syntax or code marks. */
function markName(raw: string): string {
  return raw
    .replace(LEADING_SIGNS, "")
    .replace(LINK, "$1")
    .replace(/`/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

export const lines = (text: string): string[] => text.replace(/\r\n/g, "\n").split("\n");

/**
 * A heading line: its level (the count of leading `#`) and its plain text, which is null for
 * an empty heading. Undefined for a line that is not a heading.
 */
export function headingOf(line: string): { level: number; text: string | null } | undefined {
  const m = HEADING.exec(line);
  if (!m) return undefined;
  let text = (m[2] ?? "").trim();
  // A closing run of `#` is a marker only when a space precedes it ("C#" keeps its hash).
  let end = text.length;
  while (end > 0 && text[end - 1] === "#") end -= 1;
  if (end < text.length && end > 0 && /\s/.test(text[end - 1] as string)) {
    text = text.slice(0, end).trimEnd();
  }
  text = plainHeading(text);
  return { level: (m[1] as string).length, text: text === "" ? null : cutEnd(text) };
}

function headingText(line: string): string | null | undefined {
  return headingOf(line)?.text;
}

/**
 * A heading as the wiki renders it, as far as the markdown marks go: link text without its
 * address, no images, no emphasis, strike or code marks, escaped characters kept as written.
 * A run of marks only counts when it opens or closes a word, so `snake_case` and `2*3` stay.
 */
function plainHeading(raw: string): string {
  let text = raw.slice(0, HEADING_READ_MAX);
  if (isHigh(text.charCodeAt(text.length - 1))) text = text.slice(0, -1);
  text = text.replace(IMAGE, "").replace(LINK, "$1");
  return text
    .replace(MARKS, (match, escaped: string | undefined, offset: number, whole: string) => {
      if (escaped !== undefined) return escaped;
      if (match === "`") return "";
      const before = whole[offset - 1];
      const after = whole[offset + match.length];
      const opens = after !== undefined && !/\s/.test(after) && !/[\p{L}\p{N}]/u.test(before ?? "");
      const closes =
        before !== undefined && !/\s/.test(before) && !/[\p{L}\p{N}]/u.test(after ?? "");
      return opens || closes ? "" : match;
    })
    .trim();
}

const isHigh = (code: number): boolean => code >= 0xd800 && code <= 0xdbff;
const isLow = (code: number): boolean => code >= 0xdc00 && code <= 0xdfff;

/** The first 160 characters, ending in an ellipsis when cut; never ends on half a pair. */
function cutEnd(text: string): string {
  if (text.length <= SNIPPET_MAX) return text;
  let cut = SNIPPET_MAX - 1;
  if (isHigh(text.charCodeAt(cut - 1))) cut -= 1;
  return `${text.slice(0, cut)}…`;
}

/** Where `loweredIndex` in the lower-cased text falls in the original (lower-casing can change lengths). */
function originalIndex(text: string, loweredIndex: number): number {
  let lowered = 0;
  let i = 0;
  while (i < text.length && lowered < loweredIndex) {
    const ch = String.fromCodePoint(text.codePointAt(i) as number);
    lowered += ch.toLocaleLowerCase().length;
    i += ch.length;
  }
  return i;
}

/** A 160-character window of `clean` showing the first occurrence of `needle` (lower-case). */
function windowAround(clean: string, needle: string): string {
  const found = clean.toLocaleLowerCase().indexOf(needle);
  const at = found === -1 ? 0 : originalIndex(clean, found);
  const mid = at + Math.floor(needle.length / 2);
  // A leading ellipsis costs one character, so a window that reaches the end holds 159.
  let start = Math.max(0, Math.min(mid - SNIPPET_MAX / 2, clean.length - (SNIPPET_MAX - 1)));
  let end: number;
  if (start === 0) {
    end = SNIPPET_MAX - 1;
  } else if (start === clean.length - (SNIPPET_MAX - 1)) {
    end = clean.length;
  } else {
    end = start + SNIPPET_MAX - 2;
  }
  if (start > 0 && isLow(clean.charCodeAt(start))) start += 1;
  if (end < clean.length && isHigh(clean.charCodeAt(end - 1))) end -= 1;
  return `${start > 0 ? "…" : ""}${clean.slice(start, end)}${end < clean.length ? "…" : ""}`;
}

function snippetOf(line: string, needle: string): string {
  const clean = line
    .replace(LEADING_MARKERS, "")
    .replace(LINK, "$1")
    .replace(EMPHASIS_AND_CODE, "")
    .replace(/\s+/g, " ")
    .trim();
  return clean.length <= SNIPPET_MAX ? clean : windowAround(clean, needle);
}

/**
 * Where the pages mention `query`: the whole trimmed query as one case-insensitive substring,
 * compared with each line as plain text (never as a pattern).
 */
export function findInPages(
  pages: PageText[],
  query: string,
  limit: number = DEFAULT_LIMIT,
): FindResponse {
  const needle = query.trim().toLocaleLowerCase();
  const matches: FindMatch[] = [];
  if (needle === "") return { matches, truncated: false };
  for (const page of pages) {
    let heading: string | null = null;
    for (const line of lines(page.text)) {
      const own = headingText(line);
      if (!line.toLocaleLowerCase().includes(needle)) {
        if (own !== undefined) heading = own;
        continue;
      }
      if (matches.length >= limit) return { matches, truncated: true };
      matches.push({
        pageTitle: page.title,
        pageUrl: page.url,
        heading,
        snippet: snippetOf(line, needle),
      });
      // A heading line is found under the heading above it, and heads what follows.
      if (own !== undefined) heading = own;
    }
  }
  return { matches, truncated: false };
}

/** Names the guide marks with the warning sign on a checkbox line, lower-cased, first-seen order. */
export function missableMarks(pages: PageText[]): string[] {
  const names = new Set<string>();
  for (const page of pages) {
    for (const line of lines(page.text)) {
      if (!CHECKBOX_LINE.test(line) || !line.includes(WARNING_SIGN)) continue;
      const span = BOLD_SPAN.exec(line)?.[1];
      const name = span === undefined ? "" : markName(span);
      if (name) names.add(name);
    }
  }
  return [...names];
}

const WHERE_LIMIT = 5;
/** Limiter slots a load made only for freshness leaves free for first loads. */
const FRESHNESS_RESERVE = 2;
const WHERE_MIN_LENGTH = 4;
// Fixed alternations of literals: no part of a heading can make this backtrack.
const HEADING_PARTS = /[,&/|:;()[\]—–•·→，＆／：（）；]| - | (?:and|to|or) /i;
const WORD = /[\p{L}\p{N}]+/gu;
const ONLY_DIGITS = /^\p{N}+$/u;
const HAS_LETTER = /\p{L}/u;
const GENERIC_HEADINGS = new Set([
  "notes",
  "tips",
  "story",
  "main story",
  "boss",
  "bosses",
  "item",
  "items",
  "level",
  "levels",
  "intro",
  "introduction",
  "overview",
  "walkthrough",
  "checklist",
  "achievements",
  "collectibles",
  "side quests",
  "missable",
  "missables",
  "part",
  "chapter",
  "area",
  "world",
  "town",
  "dungeon",
  "hero",
  "the hero",
  "party",
  "post game",
  "postgame",
  "early game",
  "mid game",
  "late game",
  "general",
  "optional",
  "rewards",
  "shops",
  "equipment",
  "summary",
  "contents",
  // Labels a game's status bar shows.
  "gold",
  "money",
  "score",
  "time",
  "lives",
  "life",
  "health",
  "battle",
  "combat",
  "menu",
  "mode",
  "hard mode",
  "normal mode",
  "easy mode",
  "playing",
  "paused",
  "title",
  "title screen",
  "game over",
  "credits",
  "loading",
]);
/** A status that reads "in <place>" names the place; such a match ranks first. */
const LOCATIVE_WORDS = new Set([
  "in",
  "at",
  "near",
  "inside",
  "outside",
  "entering",
  "exploring",
  "visiting",
  "around",
]);
/** Words must be this long to be allowed one wrong letter. */
const NEAR_MIN_LENGTH = 6;
/** One of these between a locative word and a place does not break the "in <place>" reading. */
const ARTICLES = new Set(["the", "a", "an"]);

/**
 * Composed form, lower-case, every character that is not a letter or number a space, runs
 * collapsed, trimmed.
 */
const normalise = (text: string): string =>
  text
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, " ")
    .trim();

/** The part without its leading tokens that are pure numbers ("1. Sample Town" gives "Sample Town"). */
function withoutLeadingNumbers(part: string): string {
  for (const word of part.matchAll(WORD)) {
    if (!ONLY_DIGITS.test(word[0])) return part.slice(word.index);
  }
  return "";
}

interface Candidate {
  /** As written in the heading. */
  phrase: string;
  /** Normalised. */
  key: string;
  words: string[];
}

const usable = (key: string): boolean =>
  key.length >= WHERE_MIN_LENGTH && HAS_LETTER.test(key) && !GENERIC_HEADINGS.has(key);

/**
 * What a heading could be called: each of its parts and the whole heading, each with and
 * without its leading numbers, minus anything too short, without a letter, or too generic.
 * A heading none of whose parts is usable once its number is dropped ("Notes and Tips") has
 * no candidates at all, however long the whole is.
 */
function headingCandidates(heading: string): Candidate[] {
  const parts = heading.split(HEADING_PARTS).map((raw) => raw.trim());
  if (!parts.some((part) => usable(normalise(withoutLeadingNumbers(part))))) return [];
  const out: Candidate[] = [];
  const seen = new Set<string>();
  for (const text of [heading, ...parts]) {
    for (const phrase of [text, withoutLeadingNumbers(text).trim()]) {
      if (seen.has(phrase)) continue;
      seen.add(phrase);
      const key = normalise(phrase);
      if (usable(key)) out.push({ phrase, key, words: key.split(" ") });
    }
  }
  return out;
}

/** True when the words differ by exactly one character substituted, inserted or removed. */
function oneEditApart(a: string, b: string): boolean {
  const [long, short] = a.length >= b.length ? [a, b] : [b, a];
  if (long.length - short.length > 1) return false;
  let i = 0;
  while (i < short.length && long[i] === short[i]) i += 1;
  if (i === short.length) return long.length !== short.length;
  const rest = long.length === short.length ? i + 1 : i;
  return long.slice(i + 1) === short.slice(rest);
}

// Match scores, best first: a place the status puts after a locative word, then exactness.
const SCORE_LOCATIVE = 2;
const SCORE_EXACT = 1;

/**
 * The best score of the candidate's words standing in the status words, or -1 for none. A word
 * of the status may be one letter off when both are long enough; such a match is not exact.
 */
function scoreWords(spoken: string[], words: string[]): number {
  let best = -1;
  for (let at = 0; at + words.length <= spoken.length; at += 1) {
    let exact = true;
    let all = true;
    for (let j = 0; j < words.length; j += 1) {
      const heard = spoken[at + j] as string;
      const word = words[j] as string;
      if (heard === word) continue;
      if (
        heard.length >= NEAR_MIN_LENGTH &&
        word.length >= NEAR_MIN_LENGTH &&
        oneEditApart(heard, word)
      ) {
        exact = false;
        continue;
      }
      all = false;
      break;
    }
    if (!all) continue;
    // A word one letter off must not turn a generic status label into a place ("Battles").
    if (!exact && GENERIC_HEADINGS.has(spoken.slice(at, at + words.length).join(" "))) continue;
    let before = at - 1;
    if (before >= 0 && ARTICLES.has(spoken[before] as string)) before -= 1;
    const locative = before >= 0 && LOCATIVE_WORDS.has(spoken[before] as string);
    best = Math.max(best, (locative ? SCORE_LOCATIVE : 0) + (exact ? SCORE_EXACT : 0));
  }
  return best;
}

/**
 * Guide headings that name something the game's status line names: the heading or a part of
 * it, word by word (a long word may be one letter off), found in the status. Per heading the
 * best candidate counts; a place after "in", "at" and the like comes first, then exact before
 * near, then the longer phrase, then document order.
 */
export function whereInPages(
  pages: PageText[],
  status: string,
  limit: number = WHERE_LIMIT,
): GuideWhereResponse {
  const spoken = normalise(status);
  if (spoken === "") return { matches: [] };
  const heard = spoken.split(" ");
  const found: { match: WhereMatch; score: number; length: number }[] = [];
  for (const page of pages) {
    const seen = new Set<string>();
    for (const line of lines(page.text)) {
      const heading = headingText(line);
      if (!heading || seen.has(heading)) continue;
      seen.add(heading);
      let best: { phrase: string; score: number; length: number } | undefined;
      for (const c of headingCandidates(heading)) {
        const score = scoreWords(heard, c.words);
        if (score < 0) continue;
        if (!best || score > best.score || (score === best.score && c.key.length > best.length)) {
          best = { phrase: c.phrase, score, length: c.key.length };
        }
      }
      if (best) {
        const { phrase, score, length } = best;
        found.push({
          match: { pageTitle: page.title, pageUrl: page.url, heading, phrase },
          score,
          length,
        });
      }
    }
  }
  // Array.prototype.sort is stable, so equal entries stay in document order.
  found.sort((a, b) => b.score - a.score || b.length - a.length);
  return { matches: found.slice(0, limit).map((f) => f.match) };
}

/** Ticked and total checkbox lines of each page that has any, in the pages' order. */
export function checkboxProgress(pages: PageText[]): GuideProgressResponse {
  const out: PageProgress[] = [];
  for (const page of pages) {
    let completed = 0;
    let total = 0;
    for (const line of lines(page.text)) {
      const box = CHECKBOX_LINE.exec(line)?.[1];
      if (box === undefined) continue;
      total += 1;
      if (box !== " ") completed += 1;
    }
    if (total > 0) out.push({ url: page.url, completed, total });
  }
  return { pages: out };
}

export interface GuidePageServiceOptions {
  index: { pageRefs(hubId: string): PageRef[] | null };
  /** The Outline client; null when no key is configured. */
  source: { docText(id: string): Promise<string> } | null;
  now?: () => number;
  /** Starts a timer and returns a function that cancels it. Defaults to `setTimeout`. */
  setTimer?: (fn: () => void, ms: number) => () => void;
  /** How long a complete set of a hub's pages is served without reloading. Default ten minutes. */
  ttlMs?: number;
  /** The same for a set still missing a page, so it is retried soon. Default one minute. */
  partialTtlMs?: number;
  /** How long a request with no held copy waits for a load. Default six seconds. */
  loadDeadlineMs?: number;
  /** Hubs held at once, oldest evicted first. Default 24. */
  maxHubs?: number;
  /** Total length of held page text across all hubs, oldest hubs evicted first. Default 30 million. */
  maxChars?: number;
  /** Process-wide ceiling on hub loads in any rolling minute. Default 6. */
  maxLoadsPerMinute?: number;
  /** Pages fetched at the same time within one load. Default 4. */
  concurrency?: number;
  /** How long a held copy is answered as is by `progress`, before a refresh starts behind it. Default one minute. */
  progressTtlMs?: number;
  /** Younger than this, a held copy is not reloaded even when `progress` is asked to refresh. Default five seconds. */
  refreshMinAgeMs?: number;
  /**
   * Told of each load that stored a hub's pages, with whether they are all of them (as
   * `guideTexts` says). Not told of an answer from the cache. A listener that throws is ignored.
   */
  onLoad?: (hubId: string, pages: PageText[], complete: boolean) => void;
}

interface CacheEntry {
  pages: PageText[];
  at: number;
  /** When a load for this hub last started (or the copy was stored), successful or not. */
  attemptAt: number;
  ttlMs: number;
  chars: number;
}

interface Loaded {
  pages: PageText[];
  /** Every page of the hub has text, fetched now or kept from the held copy. */
  complete: boolean;
}

const defaultTimer = (fn: () => void, ms: number): (() => void) => {
  const handle = setTimeout(fn, ms);
  handle.unref();
  return () => clearTimeout(handle);
};

export class GuidePageService {
  private readonly cache = new Map<string, CacheEntry>();
  private readonly inFlight = new Map<string, Promise<PageText[]>>();
  /** Start times of recent hub loads, oldest first. */
  private readonly loadTimes: number[] = [];
  private readonly now: () => number;
  private readonly setTimer: (fn: () => void, ms: number) => () => void;
  private readonly ttlMs: number;
  private readonly partialTtlMs: number;
  private readonly loadDeadlineMs: number;
  private readonly maxHubs: number;
  private readonly maxChars: number;
  private readonly maxLoadsPerMinute: number;
  private readonly concurrency: number;
  private readonly progressTtlMs: number;
  private readonly refreshMinAgeMs: number;

  constructor(private readonly opts: GuidePageServiceOptions) {
    this.now = opts.now ?? Date.now;
    this.setTimer = opts.setTimer ?? defaultTimer;
    this.ttlMs = opts.ttlMs ?? 10 * 60_000;
    this.partialTtlMs = opts.partialTtlMs ?? 60_000;
    this.loadDeadlineMs = opts.loadDeadlineMs ?? 6_000;
    this.maxHubs = opts.maxHubs ?? 24;
    this.maxChars = opts.maxChars ?? 30_000_000;
    this.maxLoadsPerMinute = opts.maxLoadsPerMinute ?? 6;
    this.concurrency = opts.concurrency ?? 4;
    this.progressTtlMs = opts.progressTtlMs ?? 60_000;
    this.refreshMinAgeMs = opts.refreshMinAgeMs ?? 5_000;
  }

  /** Null for an unknown hub. Rejects when the pages cannot be loaded and no copy is held. */
  async find(hubId: string, query: string): Promise<FindResponse | null> {
    if (this.opts.index.pageRefs(hubId) === null) return null;
    // Nothing can match, so there is nothing to load.
    if (query.trim() === "") return { matches: [], truncated: false };
    const pages = await this.pages(hubId);
    return pages && findInPages(pages, query);
  }

  /** Null for an unknown hub. The hub's page texts in tree order, from the same cache as `find`. */
  async texts(hubId: string): Promise<PageText[] | null> {
    return this.pages(hubId);
  }

  /**
   * `texts`, with whether every page of the hub has text. A set still missing a page (one that
   * failed to load, or no Outline client at all) is not complete: a line looked for in it may
   * be on the page that is missing. Null for an unknown hub; rejects as `texts` does.
   */
  async guideTexts(hubId: string): Promise<{ pages: PageText[]; complete: boolean } | null> {
    const pages = await this.pages(hubId);
    if (pages === null) return null;
    const refs = this.opts.index.pageRefs(hubId);
    if (refs === null) return null;
    const held = new Set(pages.map((p) => p.id));
    return { pages, complete: refs.every((ref) => held.has(ref.id)) };
  }

  async marks(hubId: string): Promise<GuideMarksResponse | null> {
    const pages = await this.pages(hubId);
    return pages && { missable: missableMarks(pages) };
  }

  /** Null for an unknown hub. Headings of the hub's pages that match the status line. */
  async where(hubId: string, status: string): Promise<GuideWhereResponse | null> {
    if (this.opts.index.pageRefs(hubId) === null) return null;
    // Nothing can match, so there is nothing to load.
    if (status.trim() === "") return { matches: [] };
    const pages = await this.pages(hubId);
    return pages && whereInPages(pages, status);
  }

  /**
   * Null for an unknown hub. Readers tick boxes in the wiki and expect the count to follow, so
   * a copy is trusted for a minute only (not ten); `refresh` asks for a load when the copy is
   * older than a few seconds. With a copy held it never rejects.
   */
  async progress(
    hubId: string,
    opts: { refresh?: boolean } = {},
  ): Promise<GuideProgressResponse | null> {
    const pages = await this.pages(hubId, {
      maxAgeMs: this.progressTtlMs,
      refresh: opts.refresh === true,
    });
    return pages && checkboxProgress(pages);
  }

  /**
   * The hub's pages. Without `fresh` the copy's own lifetime applies (ten minutes, or one for a
   * partial copy). With it: a copy younger than `maxAgeMs` is answered as is, an older one at
   * once with a refresh behind it, and `refresh` makes a copy older than the minimum age wait
   * for a load, answering from the held copy if none can be had in time.
   */
  private async pages(
    hubId: string,
    fresh?: { maxAgeMs: number; refresh: boolean },
  ): Promise<PageText[] | null> {
    const refs = this.opts.index.pageRefs(hubId);
    if (refs === null) return null;
    const source = this.opts.source;
    if (source === null || refs.length === 0) return [];

    const cached = this.cache.get(hubId);
    if (cached && fresh) return this.freshPages(hubId, source, refs, cached, fresh);
    if (cached && this.now() - cached.at < cached.ttlMs) return cached.pages;

    if (cached) {
      // Expired but held: answer from it now (the wiki may be slow) and refresh behind it,
      // if no refresh is running and the limiter allows one.
      if (!this.inFlight.has(hubId)) void this.startLoad(hubId, source, refs, cached);
      return cached.pages;
    }

    const load = this.inFlight.get(hubId) ?? this.startLoad(hubId, source, refs, undefined);
    if (!load) throw new Error("guide page load limit reached");
    return this.withDeadline(load);
  }

  /**
   * The held copy, or a newer one when `fresh.refresh` asks and the copy is old enough. Loads
   * started only for freshness leave limiter slots for first loads, and a hub gets at most one
   * attempt per `maxAgeMs` (per `refreshMinAgeMs` for a requested refresh), failed or not.
   * Never rejects.
   */
  private async freshPages(
    hubId: string,
    source: { docText(id: string): Promise<string> },
    refs: PageRef[],
    held: CacheEntry,
    fresh: { maxAgeMs: number; refresh: boolean },
  ): Promise<PageText[]> {
    const t = this.now();
    const age = t - held.at;
    const sinceAttempt = t - held.attemptAt;
    const running = this.inFlight.get(hubId);
    if (fresh.refresh && age >= this.refreshMinAgeMs) {
      const load =
        running ??
        (sinceAttempt >= this.refreshMinAgeMs
          ? this.startLoad(hubId, source, refs, held, FRESHNESS_RESERVE)
          : null);
      if (!load) return held.pages;
      try {
        return await this.withDeadline(load);
      } catch {
        return held.pages;
      }
    }
    if (age >= fresh.maxAgeMs && !running && sinceAttempt >= fresh.maxAgeMs) {
      void this.startLoad(hubId, source, refs, held, FRESHNESS_RESERVE);
    }
    return held.pages;
  }

  /** Starts a load unless the limiter refuses; it fills the cache whenever it finishes. */
  private startLoad(
    hubId: string,
    source: { docText(id: string): Promise<string> },
    refs: PageRef[],
    held: CacheEntry | undefined,
    reserve = 0,
  ): Promise<PageText[]> | null {
    if (!this.takeLoadSlot(reserve)) return null;
    if (held) held.attemptAt = this.now();
    const load = this.load(source, refs, held?.pages)
      .then(({ pages, complete }) => {
        this.store(hubId, {
          pages,
          at: this.now(),
          attemptAt: this.now(),
          ttlMs: complete ? this.ttlMs : this.partialTtlMs,
          chars: pages.reduce((n, p) => n + p.text.length, 0),
        });
        try {
          this.opts.onLoad?.(hubId, [...pages], complete);
        } catch {
          // A broken listener must not cost the load.
        }
        return pages;
      })
      .finally(() => this.inFlight.delete(hubId));
    // Nobody may be waiting any more (background refresh, or a request past its deadline).
    load.catch(() => undefined);
    this.inFlight.set(hubId, load);
    return load;
  }

  /** Rejects, with a fixed message, when the load takes longer than the deadline. */
  private withDeadline(load: Promise<PageText[]>): Promise<PageText[]> {
    return new Promise((resolve, reject) => {
      const cancel = this.setTimer(
        () => reject(new Error("guide pages still loading")),
        this.loadDeadlineMs,
      );
      load.then(
        (pages) => {
          cancel();
          resolve(pages);
        },
        (err: unknown) => {
          cancel();
          reject(err instanceof Error ? err : new Error("guide pages unavailable"));
        },
      );
    });
  }

  /** `reserve` slots of the minute's allowance are left for loads that may not wait. */
  private takeLoadSlot(reserve: number): boolean {
    const t = this.now();
    while (this.loadTimes.length > 0 && t - (this.loadTimes[0] as number) >= 60_000) {
      this.loadTimes.shift();
    }
    if (this.loadTimes.length >= this.maxLoadsPerMinute - reserve) return false;
    this.loadTimes.push(t);
    return true;
  }

  /**
   * The hub's pages, in the refs' order. A page that fails keeps the text the held copy has
   * for it. Rejects, with a fixed message, when no page could be fetched at all.
   */
  private async load(
    source: { docText(id: string): Promise<string> },
    refs: PageRef[],
    held: PageText[] | undefined,
  ): Promise<Loaded> {
    const texts: (string | null)[] = new Array<string | null>(refs.length).fill(null);
    let next = 0;
    const worker = async (): Promise<void> => {
      while (next < refs.length) {
        const i = next;
        next += 1;
        try {
          const text = await source.docText((refs[i] as PageRef).id);
          if (typeof text === "string") texts[i] = text;
        } catch {
          // This page is skipped; an upstream message must never travel on.
        }
      }
    };
    const workers = Math.max(1, Math.min(this.concurrency, refs.length));
    await Promise.all(Array.from({ length: workers }, worker));
    if (texts.every((t) => t === null)) throw new Error("guide pages unavailable");

    const heldText = new Map((held ?? []).map((p) => [p.id, p.text]));
    const pages: PageText[] = [];
    refs.forEach((ref, i) => {
      const text = texts[i] ?? heldText.get(ref.id);
      if (text !== undefined) pages.push({ id: ref.id, title: ref.title, url: ref.url, text });
    });
    return { pages, complete: pages.length === refs.length };
  }

  private store(hubId: string, entry: CacheEntry): void {
    this.cache.delete(hubId);
    this.cache.set(hubId, entry);
    let chars = 0;
    for (const e of this.cache.values()) chars += e.chars;
    for (const key of this.cache.keys()) {
      if (this.cache.size <= this.maxHubs && chars <= this.maxChars) break;
      // The hub just stored stays, even when it alone is over the bound.
      if (key === hubId) continue;
      chars -= (this.cache.get(key) as CacheEntry).chars;
      this.cache.delete(key);
    }
  }
}
