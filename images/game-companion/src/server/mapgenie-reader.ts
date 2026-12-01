import { createHash } from "node:crypto";
import {
  chmod,
  mkdir,
  readdir,
  readFile,
  rename,
  rm,
  stat,
  utimes,
  writeFile,
} from "node:fs/promises";
import { join } from "node:path";
import type { MapGenieAccount } from "./mapgenie-account.js";
import {
  MapGenieBlocked,
  MapGenieHttpError,
  type HttpReply,
  type MapGenieHttp,
  type RequestKind,
} from "./mapgenie-http.js";
import {
  CHALLENGE,
  MapGenieShapeError,
  choosePreset,
  countMap,
  parseMapData,
  parseMapPage,
  parseSitemap,
  parseUserData,
  type MapMarkers,
  type MapPage,
  type MapProgress,
  type UserData,
} from "./mapgenie-parse.js";

export interface GameRead {
  game: string;
  /** The first map page's game title. */
  title: string;
  maps: MapProgress[];
}

export interface MapGenieReaderOptions {
  http: Pick<MapGenieHttp, "request" | "stopForChallenge" | "remaining">;
  account: Pick<MapGenieAccount, "userMapData">;
  cacheDir: string;
  now?: () => number;
  /** How long a public read, or its failure, is good for. */
  maxAgeMs?: number;
  log?: (line: string, extra?: Record<string, string | number>) => void;
}

const MAX_AGE_MS = 86_400_000;
const PRUNE_AGE_MS = 7 * 86_400_000;
const PRUNE_EVERY_MS = 86_400_000;
const SITEMAP_PATH = "/sitemap.xml";
/** A cache file, or the temp file one is written through. */
const CACHE_NAME = /^[0-9a-f]{64}(?:\.\d+\.\d+\.tmp)?$/;

/**
 * One game's Map Genie progress: every map's public page and markers through a 24 h disk cache,
 * and the owner's finds read fresh from the account each time.
 *
 * A public URL that failed is remembered (in memory) for as long as a good read would have been
 * cached, so steady-state reads cost one account request per map and a broken URL costs one
 * request a day. A game is read whole or not at all.
 */
export class MapGenieReader {
  private readonly http: MapGenieReaderOptions["http"];
  private readonly account: MapGenieReaderOptions["account"];
  private readonly cacheDir: string;
  private readonly now: () => number;
  private readonly maxAgeMs: number;
  private readonly log: (line: string, extra?: Record<string, string | number>) => void;
  /** Path → the parsed body, and the mtime of the cache file it was parsed from. */
  private readonly parsed = new Map<string, { mtimeMs: number; value: unknown }>();
  /** Path → the error its last fetch ended in, and when. */
  private readonly failed = new Map<string, { at: number; error: Error }>();
  private readonly inFlight = new Map<string, Promise<unknown>>();
  private prunedAt: number | null = null;
  private tempSeq = 0;
  private writeFailing = false;

  constructor(opts: MapGenieReaderOptions) {
    this.http = opts.http;
    this.account = opts.account;
    this.cacheDir = opts.cacheDir;
    this.now = opts.now ?? Date.now;
    this.maxAgeMs = opts.maxAgeMs ?? MAX_AGE_MS;
    this.log = opts.log ?? (() => undefined);
  }

  /** The maps to read: `guideMaps` when non-empty, else the sitemap's list ([] when it has none). */
  async mapsFor(slug: string, guideMaps: string[]): Promise<string[]> {
    if (guideMaps.length > 0) return [...guideMaps];
    const games = await this.publicRead(SITEMAP_PATH, "page", parseSitemap);
    return [...(games.get(slug) ?? [])];
  }

  /** Every map or a throw: never partial. */
  async readGame(slug: string, maps: string[]): Promise<GameRead> {
    if (maps.length === 0) throw new MapGenieShapeError("game has no maps");

    // Everything public first: a game whose pages cannot all be read costs no account request.
    const publics: { map: string; path: string; page: MapPage; markers: MapMarkers }[] = [];
    for (const map of maps) {
      const path = `/${slug}/maps/${map}`;
      const page = await this.publicRead(path, "page", parseMapPage);
      const markers = await this.publicRead(
        `/api/v1/maps/${page.mapId}/data`,
        "map_data",
        parseMapData,
      );
      publics.push({ map, path, page, markers });
    }

    if (this.http.remaining() < maps.length) throw new MapGenieBlocked("budget");

    const users: UserData[] = [];
    for (const { path, page } of publics) {
      users.push(
        parseUserData(await this.account.userMapData(page.mapId, `https://mapgenie.io${path}`)),
      );
    }

    // Presets belong to the game, so every map's reply lists the same ones.
    const preset = choosePreset(users[0]?.presets ?? []);
    const progress = publics.map(({ map, page, markers }, i) => {
      const counted = countMap(map, page, markers, users[i] as UserData, preset);
      if (counted.mismatches > 0) {
        this.log("mapgenie count mismatch", { game: slug, map, filters: counted.mismatches });
      }
      return counted;
    });
    return { game: slug, title: publics[0]?.page.gameTitle ?? "", maps: progress };
  }

  /** One public URL's parsed body. Concurrent callers for the same path share one read. */
  private publicRead<T>(path: string, kind: RequestKind, parse: (text: string) => T): Promise<T> {
    const running = this.inFlight.get(path);
    if (running) return running as Promise<T>;
    const run = this.cachedOrFetched(path, kind, parse).finally(() => {
      this.inFlight.delete(path);
    });
    this.inFlight.set(path, run);
    return run;
  }

  private fresh(at: number): boolean {
    return this.now() - at < this.maxAgeMs;
  }

  private async cachedOrFetched<T>(
    path: string,
    kind: RequestKind,
    parse: (text: string) => T,
  ): Promise<T> {
    await this.prune();
    const file = join(this.cacheDir, createHash("sha256").update(path).digest("hex"));
    const onDisk = await stat(file).then(
      (s) => s.mtimeMs,
      () => null,
    );

    // The memo stands in for the file while the file is the one it came from, and when there is
    // no file at all: a cache that cannot be written must not turn into a fetch per read.
    const memo = this.parsed.get(path);
    if (memo && this.fresh(memo.mtimeMs) && (onDisk === null || onDisk === memo.mtimeMs)) {
      return memo.value as T;
    }
    if (onDisk !== null && this.fresh(onDisk)) {
      try {
        const value = parse(await readFile(file, "utf8"));
        this.parsed.set(path, { mtimeMs: onDisk, value });
        return value;
      } catch {
        // Unreadable or damaged: fetched again below, which replaces it.
      }
    }

    const failure = this.failed.get(path);
    if (failure && this.fresh(failure.at)) throw failure.error;

    // A failure is remembered only when Map Genie answered: a request that was never sent, or got
    // no reply, says nothing about the URL, and the HTTP layer's own blocks cover those.
    const at = this.now();
    const remember = (error: Error): Error => {
      this.failed.set(path, { at, error });
      return error;
    };
    let reply: HttpReply;
    try {
      reply = await this.http.request("GET", path, kind);
    } catch (err) {
      if (err instanceof MapGenieHttpError && err.status !== null) remember(err);
      throw err;
    }
    if (reply.status !== 200) throw remember(new MapGenieHttpError(reply.status));
    let value: T;
    try {
      value = parse(reply.text);
    } catch (err) {
      // A real page can mention a captcha, so only a body that is not the page counts as one.
      if (CHALLENGE.test(reply.text)) {
        this.http.stopForChallenge();
        throw remember(new MapGenieBlocked("challenge"));
      }
      throw remember(
        err instanceof MapGenieShapeError
          ? err
          : new MapGenieShapeError("the reply could not be parsed"),
      );
    }
    this.failed.delete(path);
    this.parsed.set(path, { mtimeMs: await this.store(file, reply.text, at), value });
    return value;
  }

  /** Writes a body that parsed, dated `at`. Returns the mtime the file ended up with. */
  private async store(file: string, text: string, at: number): Promise<number> {
    const temp = `${file}.${process.pid}.${++this.tempSeq}.tmp`;
    try {
      await mkdir(this.cacheDir, { recursive: true, mode: 0o700 });
      await chmod(this.cacheDir, 0o700);
      await writeFile(temp, text, { mode: 0o600 });
      // The injected clock dates the file, so freshness never mixes two clocks.
      await utimes(temp, new Date(at), new Date(at));
      await rename(temp, file);
      const { mtimeMs } = await stat(file);
      this.writeFailing = false;
      return mtimeMs;
    } catch {
      await rm(temp, { force: true }).catch(() => undefined);
      if (!this.writeFailing) this.log("mapgenie cache write failed");
      this.writeFailing = true;
      return at;
    }
  }

  /** Deletes cache files older than a week: on the first read, then once a day. */
  private async prune(): Promise<void> {
    const now = this.now();
    if (this.prunedAt !== null && now - this.prunedAt < PRUNE_EVERY_MS) return;
    this.prunedAt = now;
    let names: string[];
    try {
      names = await readdir(this.cacheDir);
    } catch {
      return;
    }
    for (const name of names) {
      if (!CACHE_NAME.test(name)) continue;
      const file = join(this.cacheDir, name);
      try {
        if (now - (await stat(file)).mtimeMs > PRUNE_AGE_MS) await rm(file, { force: true });
      } catch {
        // Gone already, or not ours to remove: the next prune looks again.
      }
    }
  }
}
