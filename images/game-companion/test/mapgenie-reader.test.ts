import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readdir, rm, stat, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  MapGenieBlocked,
  MapGenieHttpError,
  type HttpReply,
  type RequestKind,
} from "../src/server/mapgenie-http.js";
import { MapGenieShapeError } from "../src/server/mapgenie-parse.js";
import { MapGenieReader } from "../src/server/mapgenie-reader.js";

// Everything here is invented: the game, its maps, the markers and the finds.
const T0 = Date.UTC(2026, 10, 5, 12, 0, 0);
const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

const SITEMAP = "/sitemap.xml";
const TOWN_PAGE = "/example-quest/maps/town";
const CAVES_PAGE = "/example-quest/maps/caves";
const TOWN_DATA = "/api/v1/maps/1100/data";
const CAVES_DATA = "/api/v1/maps/1200/data";
const PUBLIC = [TOWN_PAGE, TOWN_DATA, CAVES_PAGE, CAVES_DATA];

const loc = (path: string): string => `<url><loc>https://mapgenie.io/${path}</loc></url>`;
const SITEMAP_XML = [
  "<urlset>",
  loc("example-quest"),
  loc("example-quest/maps/town"),
  loc("example-quest/maps/caves"),
  loc("mapless-game"),
  "</urlset>",
].join("\n");

const GROUPS = [
  { id: 1, title: "Loot" },
  { id: 2, title: "Places" },
];
const CHESTS = { id: 3, group_id: 1, title: "Chests" };
const SHRINES = { id: 4, group_id: 2, title: "Shrines", locations_count: 1 };

function mapPage(id: number, categories: unknown[]): string {
  return [
    "<html><head><script>",
    `window.game = ${JSON.stringify({ id: 7, title: "Example Quest" })};`,
    `window.mapData = ${JSON.stringify({ map: { id }, groups: GROUPS, categories })};`,
    "window.user = null;",
    "</script></head><body></body></html>",
  ].join("\n");
}

const mapData = (locations: [number, number][]): string =>
  JSON.stringify({ locations: locations.map(([id, category_id]) => ({ id, category_id })) });

const TOWN_HTML = mapPage(1100, [{ ...CHESTS, locations_count: 2 }, SHRINES]);
const CAVES_HTML = mapPage(1200, [{ ...CHESTS, locations_count: 1 }]);

const USER: Record<number, unknown> = {
  1100: {
    locations: { "501": true },
    trackedCategoryIds: [3],
    presets: [{ id: 1, title: "Mythic", categories: [3], is_demo_preset: false }],
  },
  // No presets here: the first map's decide what is in the preset.
  1200: { locations: { "601": true }, trackedCategoryIds: [], presets: [] },
};

const TOWN = {
  map: "town",
  filters: [
    { group: "Loot", filter: "Chests", found: 1, total: 2, tracked: true, inPreset: true },
    { group: "Places", filter: "Shrines", found: 0, total: 1, tracked: false, inPreset: false },
  ],
  withheld: [],
  mismatches: 0,
};
const CAVES = {
  map: "caves",
  filters: [
    { group: "Loot", filter: "Chests", found: 1, total: 1, tracked: false, inPreset: true },
  ],
  withheld: [],
  mismatches: 0,
};

type Reply = { status: number; text: string };
const ok = (text: string): Reply => ({ status: 200, text });
const cacheName = (path: string): string => createHash("sha256").update(path).digest("hex");

let dir: string;
let now: number;
/** Every call that would reach Map Genie, in order: `page <path>`, `map_data <path>`, `user <id>`. */
let calls: string[];
let replies: Map<string, Reply>;
let remaining: number;
let challengeStops: number;
let logs: { line: string; extra?: Record<string, string | number> }[];

const http = {
  request(method: "GET" | "POST", path: string, kind: RequestKind): Promise<HttpReply> {
    calls.push(`${kind} ${path}`);
    const reply = replies.get(path);
    if (method !== "GET" || !reply) return Promise.reject(new Error(`unexpected ${path}`));
    return Promise.resolve({ ...reply, headers: new Headers() });
  },
  stopForChallenge(): void {
    challengeStops += 1;
  },
  remaining: (): number => remaining,
};

const account = {
  userMapData(mapId: number, referer: string): Promise<unknown> {
    calls.push(`user ${mapId} ${referer}`);
    return Promise.resolve(USER[mapId]);
  },
};

function reader(): MapGenieReader {
  return new MapGenieReader({
    http,
    account,
    cacheDir: dir,
    now: () => now,
    log: (line, extra) => logs.push(extra ? { line, extra } : { line }),
  });
}

const sent = (path: string): number => calls.filter((c) => c.endsWith(` ${path}`)).length;
const userReads = (): string[] => calls.filter((c) => c.startsWith("user "));
const publicReads = (): string[] => calls.filter((c) => !c.startsWith("user "));
const USER_READS = [
  "user 1100 https://mapgenie.io/example-quest/maps/town",
  "user 1200 https://mapgenie.io/example-quest/maps/caves",
];

beforeEach(async () => {
  dir = await mkdtemp(join(tmpdir(), "mapgenie-reader-"));
  now = T0;
  calls = [];
  remaining = 400;
  challengeStops = 0;
  logs = [];
  replies = new Map([
    [SITEMAP, ok(SITEMAP_XML)],
    [TOWN_PAGE, ok(TOWN_HTML)],
    [
      TOWN_DATA,
      ok(
        mapData([
          [501, 3],
          [502, 3],
          [503, 4],
        ]),
      ),
    ],
    [CAVES_PAGE, ok(CAVES_HTML)],
    [CAVES_DATA, ok(mapData([[601, 3]]))],
  ]);
});

afterEach(async () => {
  await rm(dir, { recursive: true, force: true });
});

describe("MapGenieReader", () => {
  it("reads every map and counts", async () => {
    const read = await reader().readGame("example-quest", ["town", "caves"]);
    expect(read).toEqual({ game: "example-quest", title: "Example Quest", maps: [TOWN, CAVES] });
    expect(logs).toEqual([]);
  });

  it("logs a count mismatch", async () => {
    // The page lists 2 chests; the data has 1.
    replies.set(TOWN_DATA, ok(mapData([[501, 3]])));
    const read = await reader().readGame("example-quest", ["town"]);
    expect(read.maps[0]?.mismatches).toBe(2);
    expect(logs).toEqual([
      {
        line: "mapgenie count mismatch",
        extra: { game: "example-quest", map: "town", filters: 2 },
      },
    ]);
  });

  it("refuses a game with no maps", async () => {
    await expect(reader().readGame("example-quest", [])).rejects.toThrow(
      new MapGenieShapeError("game has no maps"),
    );
    expect(calls).toEqual([]);
  });

  it("mapsFor prefers the guide's maps and falls back to the sitemap", async () => {
    const r = reader();
    expect(await r.mapsFor("example-quest", ["town"])).toEqual(["town"]);
    expect(calls).toEqual([]);

    expect(await r.mapsFor("example-quest", [])).toEqual(["town", "caves"]);
    expect(calls).toEqual([`page ${SITEMAP}`]);

    now += HOUR;
    expect(await r.mapsFor("example-quest", [])).toEqual(["town", "caves"]);
    expect(await r.mapsFor("mapless-game", [])).toEqual([]);
    expect(await r.mapsFor("unknown-game", [])).toEqual([]);
    expect(await reader().mapsFor("example-quest", [])).toEqual(["town", "caves"]);
    expect(calls).toEqual([`page ${SITEMAP}`]);
  });

  it("serves public data from the cache for 24 h", async () => {
    const r = reader();
    const first = await r.readGame("example-quest", ["town", "caves"]);
    expect(publicReads()).toHaveLength(4);

    calls = [];
    now = T0 + HOUR;
    expect(await r.readGame("example-quest", ["town", "caves"])).toEqual(first);
    expect(calls).toEqual(USER_READS);

    calls = [];
    expect(await reader().readGame("example-quest", ["town", "caves"])).toEqual(first);
    expect(calls).toEqual(USER_READS);

    // The last moment the cache is still fresh, then the first it is not.
    for (const r2 of [r, reader()]) {
      calls = [];
      now = T0 + DAY - 1;
      await r2.readGame("example-quest", ["town", "caves"]);
      expect(calls).toEqual(USER_READS);
    }
    calls = [];
    now = T0 + DAY + 1000;
    expect(await r.readGame("example-quest", ["town", "caves"])).toEqual(first);
    expect(publicReads()).toHaveLength(4);
    expect(userReads()).toEqual(USER_READS);
  });

  it("writes cache files privately and leaves no temp file behind", async () => {
    await reader().readGame("example-quest", ["town", "caves"]);
    expect((await readdir(dir)).sort()).toEqual(PUBLIC.map(cacheName).sort());
    expect((await stat(dir)).mode & 0o777).toBe(0o700);
    expect((await stat(join(dir, cacheName(TOWN_PAGE)))).mode & 0o777).toBe(0o600);
  });

  it("reads public data before any user data", async () => {
    await reader().readGame("example-quest", ["town", "caves"]);
    expect(calls).toEqual([
      `page ${TOWN_PAGE}`,
      `map_data ${TOWN_DATA}`,
      `page ${CAVES_PAGE}`,
      `map_data ${CAVES_DATA}`,
      ...USER_READS,
    ]);
  });

  it("fails the whole game when one map fails", async () => {
    replies.set(CAVES_DATA, { status: 404, text: "" });
    await expect(reader().readGame("example-quest", ["town", "caves"])).rejects.toThrow(
      MapGenieHttpError,
    );
    expect(userReads()).toEqual([]);
  });

  it("fails the whole game when one map's user read fails", async () => {
    const r = new MapGenieReader({
      http,
      cacheDir: dir,
      now: () => now,
      account: {
        userMapData: (mapId, referer) =>
          mapId === 1200
            ? Promise.reject(new MapGenieHttpError(null))
            : account.userMapData(mapId, referer),
      },
    });
    await expect(r.readGame("example-quest", ["town", "caves"])).rejects.toThrow(MapGenieHttpError);
  });

  it.each([
    ["a 404 page", { status: 404, text: "Not Found" }, MapGenieHttpError],
    [
      "an unparseable 200 page",
      ok("<html><body>Under maintenance</body></html>"),
      MapGenieShapeError,
    ],
  ])("does not refetch a failed public URL the same day: %s", async (_name, reply, error) => {
    replies.set(CAVES_PAGE, reply);
    const r = reader();
    await expect(r.readGame("example-quest", ["town", "caves"])).rejects.toThrow(error);
    now += 5 * MINUTE;
    await expect(r.readGame("example-quest", ["town", "caves"])).rejects.toThrow(error);
    expect(sent(CAVES_PAGE)).toBe(1);
    expect(sent(TOWN_PAGE)).toBe(1);
    expect(userReads()).toEqual([]);
    expect(challengeStops).toBe(0);
    expect((await readdir(dir)).sort()).toEqual([TOWN_PAGE, TOWN_DATA].map(cacheName).sort());

    // The next day it is tried again.
    now = T0 + DAY + 1000;
    replies.set(CAVES_PAGE, ok(CAVES_HTML));
    await r.readGame("example-quest", ["town", "caves"]);
    expect(sent(CAVES_PAGE)).toBe(2);
  });

  it.each([
    ["a 503", new MapGenieHttpError(503)],
    ["a 429", new MapGenieHttpError(429)],
    ["no reply", new MapGenieHttpError(null)],
    ["a block", new MapGenieBlocked("backoff")],
  ])("leaves an error the request threw to its backoff: %s", async (_name, thrown) => {
    let failure: Error | null = thrown;
    const r = new MapGenieReader({
      http: {
        ...http,
        request: (method, path, kind) => {
          if (path !== TOWN_PAGE || !failure) return http.request(method, path, kind);
          calls.push(`${kind} ${path}`);
          return Promise.reject(failure);
        },
      },
      account,
      cacheDir: dir,
      now: () => now,
    });
    await expect(r.readGame("example-quest", ["town"])).rejects.toThrow(thrown);
    expect(userReads()).toEqual([]);

    // Thrown once, then the page is back.
    failure = null;
    now += 5 * MINUTE;
    const read = await r.readGame("example-quest", ["town"]);
    expect(read.maps).toEqual([TOWN]);
    expect(sent(TOWN_PAGE)).toBe(2);
  });

  it("a challenge page blocks reads", async () => {
    replies.set(TOWN_PAGE, ok("<html><title>Just a moment...</title></html>"));
    const r = reader();
    const failure = await r.readGame("example-quest", ["town", "caves"]).catch((e: unknown) => e);
    expect(failure).toBeInstanceOf(MapGenieBlocked);
    expect((failure as MapGenieBlocked).reason).toBe("challenge");
    expect(challengeStops).toBe(1);
    expect(calls).toEqual([`page ${TOWN_PAGE}`]);
    expect(await readdir(dir)).toEqual([]);

    now += 5 * MINUTE;
    await expect(r.readGame("example-quest", ["town", "caves"])).rejects.toThrow(MapGenieBlocked);
    expect(calls).toEqual([`page ${TOWN_PAGE}`]);
    expect(challengeStops).toBe(1);
  });

  it("a Fastly client challenge page blocks reads", async () => {
    replies.set(TOWN_PAGE, ok("<html><title>Client Challenge</title></html>"));
    const failure = await reader()
      .readGame("example-quest", ["town"])
      .catch((e: unknown) => e);
    expect(failure).toBeInstanceOf(MapGenieBlocked);
    expect((failure as MapGenieBlocked).reason).toBe("challenge");
    expect(challengeStops).toBe(1);
  });

  it("does not take a page that parses for a challenge", async () => {
    replies.set(TOWN_PAGE, ok(`${TOWN_HTML}<script src="/recaptcha.js"></script>`));
    await reader().readGame("example-quest", ["town"]);
    expect(challengeStops).toBe(0);
  });

  it("skips user reads when the budget cannot cover them", async () => {
    remaining = 1;
    const failure = await reader()
      .readGame("example-quest", ["town", "caves"])
      .catch((e: unknown) => e);
    expect(failure).toBeInstanceOf(MapGenieBlocked);
    expect((failure as MapGenieBlocked).reason).toBe("budget");
    expect(userReads()).toEqual([]);
    expect(publicReads()).toHaveLength(4);
  });

  it("refetches a cache file that no longer parses", async () => {
    await reader().readGame("example-quest", ["town"]);
    const file = join(dir, cacheName(TOWN_PAGE));
    await writeFile(file, "truncated");
    await utimes(file, new Date(T0), new Date(T0));
    calls = [];
    await reader().readGame("example-quest", ["town"]);
    expect(publicReads()).toEqual([`page ${TOWN_PAGE}`]);
  });

  it("keeps reading from memory when the cache cannot be written", async () => {
    // A cache directory under a regular file: nothing can be created there.
    await writeFile(join(dir, "blocker"), "");
    const r = new MapGenieReader({
      http,
      account,
      cacheDir: join(dir, "blocker", "cache"),
      now: () => now,
      log: (line) => logs.push({ line }),
    });
    for (let i = 0; i < 4; i++) {
      const read = await r.readGame("example-quest", ["town"]);
      expect(read.maps).toEqual([TOWN]);
      now += 5 * MINUTE;
    }
    expect(publicReads()).toEqual([`page ${TOWN_PAGE}`, `map_data ${TOWN_DATA}`]);
    expect(logs).toEqual([{ line: "mapgenie cache write failed" }]);

    // The memory copy ages out like a file would.
    now = T0 + DAY + 1000;
    await r.readGame("example-quest", ["town"]);
    expect(publicReads()).toHaveLength(4);
  });

  it("keeps reading from memory when an expired cache file cannot be replaced", async () => {
    await reader().readGame("example-quest", ["town"]);
    // A directory where each temp file would go, so every later write fails and the old files stay.
    for (const path of [TOWN_PAGE, TOWN_DATA]) {
      for (let seq = 1; seq <= 8; seq++) {
        await mkdir(join(dir, `${cacheName(path)}.${process.pid}.${seq}.tmp`));
      }
    }
    calls = [];
    now = T0 + DAY + 1000;
    const r = reader();
    for (let i = 0; i < 4; i++) {
      const read = await r.readGame("example-quest", ["town"]);
      expect(read.maps).toEqual([TOWN]);
      now += 5 * MINUTE;
    }
    expect(publicReads()).toEqual([`page ${TOWN_PAGE}`, `map_data ${TOWN_DATA}`]);
    expect(logs).toEqual([{ line: "mapgenie cache write failed" }]);
    expect((await stat(join(dir, cacheName(TOWN_PAGE)))).mtimeMs).toBe(T0);
  });

  it("prunes old cache files", async () => {
    const aged = async (name: string, age: number): Promise<void> => {
      await writeFile(join(dir, name), "old");
      const at = new Date(now - age);
      await utimes(join(dir, name), at, at);
    };
    const old = cacheName("/old-game/maps/gone");
    const recent = cacheName("/old-game/maps/kept");
    await aged(old, 7 * DAY + 1000);
    await aged(recent, 6 * DAY);
    await aged("notes.txt", 30 * DAY);
    const r = reader();
    await r.readGame("example-quest", ["town"]);
    const names = await readdir(dir);
    expect(names).not.toContain(old);
    expect(names).toContain(recent);
    // Not a cache file: not this reader's to delete.
    expect(names).toContain("notes.txt");

    // At most once a day.
    now = T0 + HOUR;
    await aged(old, 8 * DAY);
    await r.readGame("example-quest", ["town"]);
    expect(await readdir(dir)).toContain(old);
    now = T0 + DAY + 1000;
    await r.readGame("example-quest", ["town"]);
    expect(await readdir(dir)).not.toContain(old);
  });
});
