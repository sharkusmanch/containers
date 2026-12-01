import { chmod, mkdir, readdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import type { MapGenieNeedView } from "../shared/types.js";
import type { Detector } from "./detector.js";
import { parseGuideMaps, type GuideIndex } from "./guide-index.js";
import type { GuidePageService, PageText } from "./guide-pages.js";
import { MapGenieSignInError, type MapGenieAccount } from "./mapgenie-account.js";
import { MapGenieBlocked, MapGenieHttpError, type MapGenieHttp } from "./mapgenie-http.js";
import type { GameSnapshot, MapGenieSnapshot } from "./mapgenie-metrics.js";
import {
  parseNeedsTable,
  resolveNeeds,
  type NeedRow,
  type NeedScope,
  type NeedsTable,
} from "./mapgenie-needs.js";
import {
  MapGenieShapeError,
  type FilterCount,
  type MapProgress,
  type WithheldCount,
} from "./mapgenie-parse.js";
import type { MapGenieReader } from "./mapgenie-reader.js";

export interface MapGenieProgressOptions {
  detector: Pick<Detector, "current">;
  index: Pick<GuideIndex, "available" | "lookup" | "mapGenieSlugs" | "tree">;
  pages: Pick<GuidePageService, "guideTexts">;
  reader: Pick<MapGenieReader, "readGame" | "mapsFor">;
  http: Pick<MapGenieHttp, "counters" | "budgetExhausted" | "challengeBlocked">;
  account: Pick<MapGenieAccount, "signInBlocked">;
  stateDir: string;
  /** The least time between two reads of one game. */
  pollMs: number;
  /** How long after play stops the one last read is made. */
  finalDelayMs: number;
  /** How often the gate looks at what is being played. Default 30 s. */
  tickMs?: number;
  /** A game is read no more often than this per map. Default 60 s. */
  perMapMs?: number;
  now?: () => number;
  log?: (line: string, extra?: Record<string, string | number>) => void;
}

/** What is kept for one Map Genie game slug. Times are in milliseconds. */
interface SlugState {
  /** From the last successful read; null before one. */
  title: string | null;
  /** The title of the guide hub the slug was found through when its latest session started. */
  guide: string | null;
  maps: MapProgress[];
  lastReadAt: number | null;
  lastAttemptAt: number | null;
  /** The maps of the last read; 1 before any. */
  mapCount: number;
  sessionActive: boolean;
  /** The finds at the session's first read; null until it. */
  baseline: number | null;
  sessionFound: number;
  /** When the one read after play stopped is due; null when none is owed. */
  finalDueAt: number | null;
  /**
   * The maps the guide listed for the slug when all of its pages were last loaded: empty when it
   * listed none, null before any such load.
   */
  guideMaps: string[] | null;
  /**
   * The rows of the guide's Filters for Achievements table at its last complete load; null
   * before one, or when the guide has no such table.
   */
  needs: NeedRow[] | null;
  /** The guide links several Map Genie games, so a row is this one's only if it names its filters. */
  needsShared: boolean;
}

/** A guide's table as its last complete load read it, and whether it serves several games. */
interface HubNeeds {
  table: NeedsTable;
  shared: boolean;
}

/** A hub's page texts, and whether they are all of its pages. */
interface HubTexts {
  texts: string[];
  complete: boolean;
}

const FILE = "progress.json";
const SLUG = /^[a-z0-9-]+$/;

type Rec = Record<string, unknown>;
const isRec = (v: unknown): v is Rec => typeof v === "object" && v !== null && !Array.isArray(v);
const isInt = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v);
const isNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const isNumOrNull = (v: unknown): v is number | null => v === null || isNum(v);
const isStrOrNull = (v: unknown): v is string | null => v === null || typeof v === "string";

function parseFilter(v: unknown): FilterCount | null {
  if (!isRec(v)) return null;
  const { group, filter, found, total, tracked, inPreset } = v;
  if (typeof group !== "string" || typeof filter !== "string") return null;
  if (!isInt(found) || !isInt(total)) return null;
  if (typeof tracked !== "boolean" || typeof inPreset !== "boolean") return null;
  return { group, filter, found, total, tracked, inPreset };
}

function parseWithheld(v: unknown): WithheldCount | null {
  if (!isRec(v)) return null;
  const { group, filter, count } = v;
  if (typeof group !== "string" || typeof filter !== "string" || !isInt(count)) return null;
  return { group, filter, count };
}

function parseMap(v: unknown): MapProgress | null {
  if (!isRec(v) || typeof v.map !== "string") return null;
  if (!Array.isArray(v.filters) || !Array.isArray(v.withheld)) return null;
  const kept = <T>(list: unknown[], parse: (item: unknown) => T | null): T[] =>
    list.map(parse).filter((item): item is T => item !== null);
  return {
    map: v.map,
    filters: kept(v.filters, parseFilter),
    withheld: kept(v.withheld, parseWithheld),
    mismatches: isInt(v.mismatches) ? v.mismatches : 0,
  };
}

const SCOPES: readonly NeedScope[] = ["achievement", "100%"];

function parseNeedRow(v: unknown): NeedRow | null {
  if (!isRec(v)) return null;
  const { achievement, scope, needs, count, filterCell } = v;
  if (typeof achievement !== "string" || achievement === "") return null;
  if (!SCOPES.includes(scope as NeedScope) || typeof needs !== "string") return null;
  if (count !== null && !(isInt(count) && count > 0)) return null;
  if (typeof filterCell !== "string") return null;
  return { achievement, scope: scope as NeedScope, needs, count, filterCell };
}

/** Stored rows, any of the wrong shape dropped; null when there is no list. */
function parseNeedRows(v: unknown): NeedRow[] | null {
  if (!Array.isArray(v)) return null;
  const list: unknown[] = v;
  return list.map(parseNeedRow).filter((r): r is NeedRow => r !== null);
}

/** A stored guide map list, or null when there is none or it is not a list of map slugs. */
function parseGuideMapList(v: unknown): string[] | null {
  if (!Array.isArray(v)) return null;
  const list: unknown[] = v;
  return list.every((m): m is string => typeof m === "string" && SLUG.test(m)) ? [...list] : null;
}

/**
 * One slug's state from the file, or null when a value the metrics print is missing or not a
 * finite number. A map or filter of the wrong shape is dropped and the rest kept.
 */
function parseState(v: unknown): SlugState | null {
  if (!isRec(v) || !Array.isArray(v.maps)) return null;
  const { title, guide, lastReadAt, lastAttemptAt, mapCount, sessionActive } = v;
  const { baseline, sessionFound, finalDueAt } = v;
  if (!isStrOrNull(title) || !isStrOrNull(guide)) return null;
  if (!isNumOrNull(lastReadAt) || !isNumOrNull(lastAttemptAt)) return null;
  if (!isInt(mapCount) || mapCount < 1 || typeof sessionActive !== "boolean") return null;
  if (!isNumOrNull(baseline) || !isNum(sessionFound) || !isNumOrNull(finalDueAt)) return null;
  return {
    title,
    guide,
    maps: v.maps.map(parseMap).filter((m): m is MapProgress => m !== null),
    lastReadAt,
    lastAttemptAt,
    mapCount,
    sessionActive,
    baseline,
    sessionFound,
    finalDueAt,
    guideMaps: parseGuideMapList(v.guideMaps),
    needs: parseNeedRows(v.needs),
    needsShared: v.needsShared === true,
  };
}

const fresh = (): SlugState => ({
  title: null,
  guide: null,
  maps: [],
  lastReadAt: null,
  lastAttemptAt: null,
  mapCount: 1,
  sessionActive: false,
  baseline: null,
  sessionFound: 0,
  finalDueAt: null,
  guideMaps: null,
  needs: null,
  needsShared: false,
});

/** Why a read failed, as one fixed word: nothing of the error's own text. */
function reasonOf(err: unknown): string {
  if (err instanceof MapGenieBlocked) return err.reason;
  if (err instanceof MapGenieSignInError) {
    return err.signInCause === "blocked" ? "blocked" : "signin";
  }
  if (err instanceof MapGenieHttpError) return err.status === null ? "network" : "http";
  if (err instanceof MapGenieShapeError) return "shape";
  return "error";
}

const foundIn = (maps: readonly MapProgress[]): number =>
  maps.reduce((sum, m) => sum + m.filters.reduce((s, f) => s + f.found, 0), 0);

/**
 * Decides when Map Genie is read at all: only for the games of the guide being played, each no
 * more often than its interval, then once more shortly after play stops, then not again.
 *
 * A session belongs to a Map Genie game slug, not to the detected platform game. All state is
 * in `<stateDir>/progress.json`, written before each read is made, so a restart neither reads
 * early nor forgets what a session has counted. Ticks run one at a time: one that finds another
 * still reading does nothing, and so does every tick before the guide index is first built.
 */
export class MapGenieProgress {
  private readonly opts: MapGenieProgressOptions;
  private readonly file: string;
  private readonly tickMs: number;
  private readonly perMapMs: number;
  private readonly now: () => number;
  private readonly games = new Map<string, SlugState>();
  /** Slug → the hub it was last current through, for a final read's map list. */
  private readonly hubOf = new Map<string, string>();
  /** Hub → its table at its last complete load, for a session that starts later. */
  private readonly hubNeeds = new Map<string, HubNeeds>();
  /** Slug → why its guide has no table, as last logged. */
  private readonly needsReported = new Map<string, string>();
  /** Rows changed since the state file was last written. */
  private needsDirty = false;
  private resolveFailed = false;
  private timer: NodeJS.Timeout | null = null;
  private busy = false;
  private writeFailing = false;
  private tempSeq = 0;

  constructor(opts: MapGenieProgressOptions) {
    this.opts = opts;
    this.file = join(opts.stateDir, FILE);
    this.tickMs = opts.tickMs ?? 30_000;
    this.perMapMs = opts.perMapMs ?? 60_000;
    this.now = opts.now ?? Date.now;
  }

  /**
   * Reads the state file. A missing one starts empty; one that cannot be read or parsed starts
   * empty too and is replaced by the next write, since it only feeds the metrics. Never rejects.
   */
  async load(): Promise<void> {
    await this.removeStaleTemps();
    let raw: string;
    try {
      raw = await readFile(this.file, "utf8");
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "ENOENT") this.unreadable();
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      parsed = null;
    }
    if (!isRec(parsed) || !isRec(parsed.games)) {
      this.unreadable();
      return;
    }
    for (const [slug, value] of Object.entries(parsed.games)) {
      const state = SLUG.test(slug) ? parseState(value) : null;
      if (state) this.games.set(slug, state);
    }
  }

  /** Ticks now, then every `tickMs`. */
  start(): void {
    if (this.timer) return;
    void this.tick();
    this.timer = setInterval(() => void this.tick(), this.tickMs);
    this.timer.unref();
  }

  stop(): void {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }

  /** One gate step. Resolves after any read it started; never rejects. */
  async tick(): Promise<void> {
    if (this.busy) return;
    this.busy = true;
    try {
      await this.step();
    } catch {
      this.log("mapgenie tick failed");
    } finally {
      this.busy = false;
    }
  }

  /**
   * Every slug with state, in a session or not. Until the guide index is built nothing can end
   * a session, so none is reported as active: a stored one would be exported for as long as the
   * wiki stays out of reach.
   */
  snapshot(): MapGenieSnapshot {
    const indexed = this.opts.index.available();
    const games: GameSnapshot[] = [...this.games].map(([game, s]) => ({
      game,
      title: s.title,
      guide: s.guide,
      maps: [...s.maps],
      lastReadAt: s.lastReadAt,
      sessionActive: indexed && s.sessionActive,
      sessionFound: s.sessionFound,
      needs: this.needsOf(s),
    }));
    return {
      games,
      requests: this.opts.http.counters(),
      signinBlocked: this.opts.account.signInBlocked(),
      challengeBlocked: this.opts.http.challengeBlocked(),
      budgetExhausted: this.opts.http.budgetExhausted(),
    };
  }

  /**
   * A load of a guide's pages, from the page service: its Filters for Achievements table is read
   * again for each of its Map Genie games played through it. Only a load of all the hub's pages
   * is believed, since the table may be on the page that is missing. Nothing is asked of Map
   * Genie, and the rows are written to the state file by the next tick. Never throws.
   */
  guideLoaded(hubId: string, pages: readonly PageText[], complete: boolean): void {
    if (!complete) return;
    try {
      const slugs = this.opts.index.mapGenieSlugs(hubId);
      if (slugs.length === 0) return;
      const needs: HubNeeds = {
        table: parseNeedsTable(pages.map((p) => p.text)),
        shared: slugs.length > 1,
      };
      this.hubNeeds.set(hubId, needs);
      const title = this.opts.index.tree(hubId)?.hub.title ?? null;
      for (const slug of slugs) {
        const s = this.games.get(slug);
        if (!s) continue;
        // The hub it is played through; after a restart, the guide its session started from.
        const through = this.hubOf.get(slug);
        if (through === undefined ? s.guide !== title : through !== hubId) continue;
        this.applyNeeds(slug, s, needs);
      }
    } catch {
      this.log("mapgenie needs failed");
    }
  }

  private applyNeeds(slug: string, s: SlugState, needs: HubNeeds): void {
    s.needs = needs.table.ok ? needs.table.rows : null;
    s.needsShared = needs.shared;
    this.needsDirty = true;
    const reason = needs.table.ok ? null : needs.table.reason;
    if (reason === null) {
      this.needsReported.delete(slug);
    } else if (this.needsReported.get(slug) !== reason) {
      this.needsReported.set(slug, reason);
      this.log("mapgenie needs unavailable", { game: slug, reason });
    }
  }

  /** The rows against the slug's last read. A failure costs only the rows, and is logged once. */
  private needsOf(s: SlugState): MapGenieNeedView[] {
    if (s.needs === null) return [];
    try {
      return resolveNeeds(s.needs, s.maps, s.needsShared);
    } catch {
      if (!this.resolveFailed) this.log("mapgenie needs failed");
      this.resolveFailed = true;
      return [];
    }
  }

  private log(line: string, extra?: Record<string, string | number>): void {
    try {
      this.opts.log?.(line, extra);
    } catch {
      // A broken logger must not stop the gate.
    }
  }

  private unreadable(): void {
    this.log("mapgenie progress file unreadable; starting empty");
  }

  /** The slugs of the game being played, each with the first hub that lists it. */
  private currentSlugs(): Map<string, { hubId: string; title: string }> {
    const current = new Map<string, { hubId: string; title: string }>();
    const { state, game } = this.opts.detector.current();
    if (state !== "playing" || !game || game.id === null) return current;
    for (const hub of this.opts.index.lookup(game.source, game.id, game.title)) {
      for (const slug of this.opts.index.mapGenieSlugs(hub.hubId)) {
        if (!current.has(slug)) current.set(slug, { hubId: hub.hubId, title: hub.title });
      }
    }
    return current;
  }

  private intervalOf(s: SlugState): number {
    return Math.max(this.opts.pollMs, s.mapCount * this.perMapMs);
  }

  private async step(): Promise<void> {
    // Until the guide index is first built no game has a guide, which is not the same as nobody
    // playing: nothing is ended, started or read, so a restart during play keeps its session.
    if (!this.opts.index.available()) return;
    const now = this.now();
    const current = this.currentSlugs();
    let changed = false;

    // Ending: play moved off the slug, so one last read is owed.
    for (const [slug, s] of this.games) {
      if (!s.sessionActive || current.has(slug)) continue;
      s.sessionActive = false;
      s.finalDueAt = now + this.opts.finalDelayMs;
      changed = true;
    }

    // Starting: back before the last read is a resume, anything else a new session.
    for (const [slug, hub] of current) {
      this.hubOf.set(slug, hub.hubId);
      let s = this.games.get(slug);
      if (!s) this.games.set(slug, (s = fresh()));
      if (s.sessionActive) continue;
      if (s.finalDueAt !== null) {
        s.finalDueAt = null;
      } else {
        s.baseline = null;
        s.sessionFound = 0;
        s.guide = hub.title;
      }
      s.sessionActive = true;
      changed = true;
      // A table the guide's pages were loaded with before this session (the page was open).
      const needs = this.hubNeeds.get(hub.hubId);
      if (needs) this.applyNeeds(slug, s, needs);
    }
    if (changed || this.needsDirty) await this.save();

    const due = [...this.games].filter(([slug, s]) => {
      const next = s.lastAttemptAt === null ? -Infinity : s.lastAttemptAt + this.intervalOf(s);
      if (current.has(slug)) return now >= next;
      return s.finalDueAt !== null && now >= Math.max(s.finalDueAt, next);
    });

    /** Hub → its pages' texts, so two slugs of one hub ask once per tick. */
    const texts = new Map<string, Promise<HubTexts>>();
    let first = true;
    for (const [slug, s] of due) {
      // An earlier read took time, and play may have stopped or started in it. A slug whose
      // part in play changed is left to the next tick, which ends or starts its session first.
      if (!first && this.currentSlugs().has(slug) !== current.has(slug)) continue;
      first = false;
      await this.read(slug, s, texts);
    }
  }

  /**
   * The maps the guide lists for the slug: none leaves the choice to the reader's sitemap, and
   * null means the guide could not say, so nothing may be read.
   *
   * Only a load of all the hub's pages is believed. With a page missing, the `Map:` line may be
   * on it, and taking that for "no line" would read every map of the sitemap, DLC maps and all.
   * The list of the last complete load is used then; with none stored there is no read.
   */
  private async guideMaps(
    slug: string,
    s: SlugState,
    texts: Map<string, Promise<HubTexts>>,
  ): Promise<string[] | null> {
    const hubId = this.hubOf.get(slug);
    // After a restart the hub of a game no longer played is unknown: its last read's maps then.
    if (hubId === undefined) return s.maps.map((m) => m.map);
    let hubTexts = texts.get(hubId);
    if (!hubTexts) {
      hubTexts = this.opts.pages.guideTexts(hubId).then(
        (loaded) => ({
          texts: (loaded?.pages ?? []).map((p) => p.text),
          complete: loaded?.complete === true,
        }),
        // Nothing of the error is kept: no pages is the same as not all of them.
        () => ({ texts: [], complete: false }),
      );
      texts.set(hubId, hubTexts);
    }
    const loaded = await hubTexts;
    if (!loaded.complete) return s.guideMaps;
    s.guideMaps = parseGuideMaps(loaded.texts).get(slug) ?? [];
    return s.guideMaps;
  }

  /** One read of one slug. A failure is logged and leaves the slug's values as they were. */
  private async read(
    slug: string,
    s: SlugState,
    texts: Map<string, Promise<HubTexts>>,
  ): Promise<void> {
    // A final read after a restart, of a game never read: with no hub and no maps to name, the
    // reader would take the sitemap's, DLC maps and all. It is dropped, and nothing is asked.
    if (!this.hubOf.has(slug) && s.maps.length === 0) {
      s.finalDueAt = null;
      await this.save();
      return;
    }
    // Saved before anything is asked: a crash mid-read must not make the next start read early,
    // and a final read is owed once whether or not it works.
    s.lastAttemptAt = this.now();
    s.finalDueAt = null;
    await this.save();
    try {
      const guideMaps = await this.guideMaps(slug, s, texts);
      if (guideMaps === null) {
        this.log("mapgenie read failed", { game: slug, reason: "guide" });
        return;
      }
      const maps = await this.opts.reader.mapsFor(slug, guideMaps);
      const read = await this.opts.reader.readGame(slug, maps);
      s.title = read.title;
      s.maps = read.maps;
      s.mapCount = Math.max(1, read.maps.length);
      s.lastReadAt = this.now();
      const found = foundIn(read.maps);
      s.baseline ??= found;
      s.sessionFound = found - s.baseline;
    } catch (err) {
      this.log("mapgenie read failed", { game: slug, reason: reasonOf(err) });
      return;
    }
    await this.save();
  }

  /** Replaces the state file. A failure is logged once and the state stays in memory. */
  private async save(): Promise<void> {
    const temp = `${this.file}.${process.pid}.${++this.tempSeq}.tmp`;
    this.needsDirty = false;
    const body = JSON.stringify({ games: Object.fromEntries(this.games) }, null, 2);
    try {
      await mkdir(this.opts.stateDir, { recursive: true, mode: 0o700 });
      await chmod(this.opts.stateDir, 0o700);
      await writeFile(temp, `${body}\n`, { mode: 0o600 });
      await chmod(temp, 0o600);
      await rename(temp, this.file);
      this.writeFailing = false;
    } catch {
      await rm(temp, { force: true }).catch(() => undefined);
      if (!this.writeFailing) this.log("mapgenie progress write failed");
      this.writeFailing = true;
    }
  }

  /** Deletes `progress.json.*.tmp` a crashed write left behind. */
  private async removeStaleTemps(): Promise<void> {
    let names: string[];
    try {
      names = await readdir(this.opts.stateDir);
    } catch {
      return;
    }
    for (const name of names) {
      if (name.startsWith(`${FILE}.`) && name.endsWith(".tmp")) {
        await rm(join(this.opts.stateDir, name), { force: true }).catch(() => undefined);
      }
    }
  }
}
