import { mkdir, mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { GuideHub, NowState, Source } from "../src/shared/types.js";
import type { Detector } from "../src/server/detector.js";
import type { PageText } from "../src/server/guide-pages.js";
import { MapGenieSignInError } from "../src/server/mapgenie-account.js";
import { MapGenieBlocked, MapGenieHttpError } from "../src/server/mapgenie-http.js";
import { renderMapGenieMetrics } from "../src/server/mapgenie-metrics.js";
import { MapGenieShapeError, type MapProgress } from "../src/server/mapgenie-parse.js";
import { MapGenieProgress } from "../src/server/mapgenie-progress.js";
import type { GameRead } from "../src/server/mapgenie-reader.js";

// Everything here is invented: the games, the guides, their maps and the finds.
const T0 = Date.UTC(2026, 10, 5, 12, 0, 0);
const TICK = 30_000;
const POLL = 300_000;
const FINAL = 180_000;
const HOUR = 3_600_000;

type Game = { source: Source; id: string | null; title: string };
const QUEST_STEAM: Game = { source: "steam", id: "4100", title: "Example Quest" };
const QUEST_XBOX: Game = { source: "xbox", id: "5200", title: "Example Quest" };
const SAGA: Game = { source: "steam", id: "4300", title: "Sample Saga" };
const PLAIN: Game = { source: "steam", id: "4500", title: "No Maps Here" };
const PACK: Game = { source: "steam", id: "4700", title: "Example Collection" };

const mapLink = (slug: string, map: string): string =>
  `[${map}](https://mapgenie.io/${slug}/maps/${map})`;

interface FakeHub {
  hubId: string;
  title: string;
  slugs: string[];
  /** Page texts; null for a hub the page service does not know. */
  texts: string[] | null;
  /** False when a page of the hub failed to load, so `texts` is not all of them. Default true. */
  complete?: boolean;
}

const QUEST_HUB: FakeHub = {
  hubId: "hub-quest",
  title: "Example Quest Guide",
  slugs: ["example-quest"],
  texts: [
    "# Overview\n\nNothing about maps here.",
    [
      "# Collectibles",
      "",
      `Maps: ${mapLink("example-quest", "town")}, ${mapLink("example-quest", "caves")}`,
      `DLC maps: ${mapLink("example-quest", "isle")}`,
    ].join("\n"),
  ],
};
const SAGA_HUB: FakeHub = {
  hubId: "hub-saga",
  title: "Sample Saga Guide",
  slugs: ["sample-saga"],
  texts: [`Map: ${mapLink("sample-saga", "world")}`],
};
const PLAIN_HUB: FakeHub = { hubId: "hub-plain", title: "No Maps Here", slugs: [], texts: [] };
const PACK_HUB: FakeHub = {
  hubId: "hub-pack",
  title: "Example Collection",
  slugs: ["pack-one", "pack-two"],
  texts: [`Map: ${mapLink("pack-one", "field")}\nMap: ${mapLink("pack-two", "tower")}`],
};

const guideHub = (h: FakeHub): GuideHub => ({
  hubId: h.hubId,
  title: h.title,
  url: `/doc/${h.hubId}`,
  source: null,
  gameId: null,
  xboxTitleId: null,
  platforms: [],
  lastPlatform: null,
  trackedOn: null,
  platformLabel: "Other",
  nowPlaying: false,
});

/** A read's maps: every find is in the first map's one filter. */
const progress = (maps: string[], found: number): MapProgress[] =>
  maps.map((map, i) => ({
    map,
    filters: [
      {
        group: "Loot",
        filter: "Chests",
        found: i === 0 ? found : 0,
        total: 40,
        tracked: true,
        inPreset: false,
      },
    ],
    withheld: [{ group: "Loot", filter: "Relics", count: 2 }],
    mismatches: 0,
  }));

const pagesOf = (texts: string[]): PageText[] =>
  texts.map((text, i) => ({ id: `p${i}`, title: `Page ${i}`, url: "/doc/x", text }));

interface Call {
  slug: string;
  at: number;
  guideMaps: string[];
  maps: string[];
}

interface Harness {
  svc: MapGenieProgress;
  dir: string;
  clock: { t: number };
  playing: { state: NowState; game: Game | null };
  /** `readGame` calls, with the maps `mapsFor` was given and returned. */
  calls: Call[];
  found: Map<string, number>;
  fail: Map<string, Error>;
  logs: { line: string; extra?: Record<string, string | number> }[];
  health: { signin: boolean; challenge: boolean; budget: boolean };
  /** Whether the guide index has been built, and whether its lookups throw. */
  index: { built: boolean; broken: boolean };
  /** Ticks every 30 s from `from` to `to` inclusive, as offsets from T0. */
  run(from: number, to: number): Promise<void>;
  tickAt(offset: number): Promise<void>;
  times(slug: string): number[];
  game(slug: string): ReturnType<MapGenieProgress["snapshot"]>["games"][number] | undefined;
  /** A second instance over the same state dir, clock and fakes. */
  restart(): Promise<MapGenieProgress>;
  /** Tells the service the page service loaded the hub's pages. */
  loaded(hub: FakeHub, complete?: boolean): void;
}

interface Setup {
  dir: string;
  pollMs?: number;
  hubs?: Record<string, FakeHub[]>;
  sitemap?: Record<string, string[]>;
  mapsFor?: (slug: string, guideMaps: string[]) => Promise<string[]>;
  guideTexts?: (hubId: string) => Promise<{ pages: PageText[]; complete: boolean } | null>;
}

const DEFAULT_HUBS: Record<string, FakeHub[]> = {
  "steam:4100": [QUEST_HUB],
  "xbox:5200": [QUEST_HUB],
  "steam:4300": [SAGA_HUB],
  "steam:4500": [PLAIN_HUB],
  "steam:4700": [PACK_HUB],
};

function setup(opts: Setup): Harness {
  const hubs = opts.hubs ?? DEFAULT_HUBS;
  const all = Object.values(hubs).flat();
  const clock = { t: T0 };
  const playing: Harness["playing"] = { state: "none", game: null };
  const calls: Call[] = [];
  const found = new Map<string, number>();
  const fail = new Map<string, Error>();
  const logs: Harness["logs"] = [];
  const health = { signin: false, challenge: false, budget: false };
  const index = { built: true, broken: false };
  const given = new Map<string, string[]>();

  const make = (): MapGenieProgress =>
    new MapGenieProgress({
      detector: {
        current: () =>
          ({ state: playing.state, game: playing.game }) as ReturnType<Detector["current"]>,
      },
      index: {
        available: () => index.built,
        lookup: (source, id) => (hubs[`${source}:${id}`] ?? []).map(guideHub),
        mapGenieSlugs: (hubId) => {
          if (index.broken) throw new Error("index broke");
          return [...(all.find((h) => h.hubId === hubId)?.slugs ?? [])];
        },
        tree: (hubId) => {
          const hub = all.find((h) => h.hubId === hubId);
          return hub ? { hub: guideHub(hub), pages: [] } : null;
        },
      },
      pages: {
        guideTexts:
          opts.guideTexts ??
          ((hubId) => {
            // Read at each call, so a test can change a hub's pages between ticks.
            const hub = all.find((h) => h.hubId === hubId);
            const texts = hub?.texts ?? null;
            return Promise.resolve(
              texts === null
                ? null
                : {
                    pages: texts.map((text, i) => ({
                      id: `p${i}`,
                      title: `Page ${i}`,
                      url: "/doc/x",
                      text,
                    })),
                    complete: hub?.complete ?? true,
                  },
            );
          }),
      },
      reader: {
        mapsFor: async (slug, guideMaps) => {
          given.set(slug, [...guideMaps]);
          if (opts.mapsFor) return opts.mapsFor(slug, guideMaps);
          return guideMaps.length > 0 ? [...guideMaps] : [...(opts.sitemap?.[slug] ?? [])];
        },
        readGame: (slug, maps): Promise<GameRead> => {
          calls.push({ slug, at: clock.t - T0, guideMaps: given.get(slug) ?? [], maps });
          const error = fail.get(slug);
          if (error) return Promise.reject(error);
          return Promise.resolve({
            game: slug,
            title: `Title of ${slug}`,
            maps: progress(maps, found.get(slug) ?? 0),
          });
        },
      },
      http: {
        counters: () => [{ kind: "user", result: "ok", value: calls.length }],
        budgetExhausted: () => health.budget,
        challengeBlocked: () => health.challenge,
      },
      account: { signInBlocked: () => health.signin },
      stateDir: opts.dir,
      pollMs: opts.pollMs ?? POLL,
      finalDelayMs: FINAL,
      now: () => clock.t,
      log: (line, extra) => logs.push(extra ? { line, extra } : { line }),
    });

  const h: Harness = {
    svc: make(),
    dir: opts.dir,
    clock,
    playing,
    calls,
    found,
    fail,
    logs,
    health,
    index,
    async tickAt(offset) {
      clock.t = T0 + offset;
      await h.svc.tick();
    },
    async run(from, to) {
      for (let t = from; t <= to; t += TICK) await h.tickAt(t);
    },
    times: (slug) => calls.filter((c) => c.slug === slug).map((c) => c.at),
    game: (slug) => h.svc.snapshot().games.find((g) => g.game === slug),
    loaded(hub, complete = true) {
      h.svc.guideLoaded(hub.hubId, pagesOf(hub.texts ?? []), complete);
    },
    async restart() {
      h.svc = make();
      await h.svc.load();
      return h.svc;
    },
  };
  return h;
}

const play = (h: Harness, game: Game): void => {
  h.playing.state = "playing";
  h.playing.game = game;
};
const stop = (h: Harness, game: Game | null = null): void => {
  h.playing.state = game ? "last-played" : "none";
  h.playing.game = game;
};

describe("MapGenieProgress", () => {
  let root: string;
  let dir: string;

  beforeEach(async () => {
    root = await mkdtemp(join(tmpdir(), "mapgenie-progress-"));
    dir = join(root, "mapgenie");
  });
  afterEach(async () => {
    await rm(root, { recursive: true, force: true });
  });

  it("does nothing while not playing", async () => {
    const h = setup({ dir });
    stop(h, QUEST_STEAM);
    await h.run(0, HOUR);
    stop(h);
    await h.run(HOUR + TICK, 2 * HOUR);
    expect(h.calls).toEqual([]);
    expect(h.svc.snapshot().games).toEqual([]);
  });

  it("does nothing for a game without an id", async () => {
    const h = setup({ dir, hubs: { "steam:null": [QUEST_HUB] } });
    play(h, { source: "steam", id: null, title: "Example Quest" });
    await h.run(0, HOUR);
    expect(h.calls).toEqual([]);
  });

  it("does nothing for a game whose guide has no Map Genie link", async () => {
    const h = setup({ dir });
    play(h, PLAIN);
    await h.run(0, HOUR);
    play(h, { source: "steam", id: "9999", title: "No Guide At All" });
    await h.run(HOUR + TICK, 2 * HOUR);
    expect(h.calls).toEqual([]);
    expect(h.svc.snapshot().games).toEqual([]);
  });

  it("reads at once, then every poll interval", async () => {
    const h = setup({ dir });
    play(h, QUEST_STEAM);
    await h.tickAt(0);
    expect(h.times("example-quest")).toEqual([0]);
    await h.run(TICK, 270_000);
    await h.tickAt(299_999);
    expect(h.times("example-quest")).toEqual([0]);
    await h.tickAt(300_000);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
    await h.run(330_000, 570_000);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
    expect(h.game("example-quest")).toMatchObject({
      title: "Title of example-quest",
      lastReadAt: T0 + 300_000,
      sessionActive: true,
    });
  });

  it("passes the guide's base maps to the reader", async () => {
    const h = setup({ dir, sitemap: { "example-quest": ["town", "caves", "isle"] } });
    play(h, QUEST_STEAM);
    await h.tickAt(0);
    expect(h.calls).toEqual([
      { slug: "example-quest", at: 0, guideMaps: ["town", "caves"], maps: ["town", "caves"] },
    ]);
  });

  it("leaves the maps to the reader when all the guide's pages list none", async () => {
    const bare: FakeHub = { ...QUEST_HUB, texts: ["# Overview\n\nNothing about maps here."] };
    const h = setup({
      dir,
      hubs: { "steam:4100": [bare] },
      sitemap: { "example-quest": ["town", "isle"] },
    });
    play(h, QUEST_STEAM);
    await h.tickAt(0);
    expect(h.calls).toEqual([
      { slug: "example-quest", at: 0, guideMaps: [], maps: ["town", "isle"] },
    ]);
  });

  describe("when a page of the guide failed to load", () => {
    // The page with the Maps: line is the one missing.
    const partial = (): FakeHub => ({ ...QUEST_HUB });
    const losePage = (hub: FakeHub): void => {
      hub.texts = ["# Overview\n\nNothing about maps here."];
      hub.complete = false;
    };
    const SITEMAP = { "example-quest": ["town", "caves", "isle"] };

    it("reads the maps of the last complete load, never the sitemap's", async () => {
      const hub = partial();
      const h = setup({ dir, hubs: { "steam:4100": [hub] }, sitemap: SITEMAP });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      losePage(hub);
      await h.tickAt(POLL);
      expect(h.calls).toEqual([
        { slug: "example-quest", at: 0, guideMaps: ["town", "caves"], maps: ["town", "caves"] },
        { slug: "example-quest", at: POLL, guideMaps: ["town", "caves"], maps: ["town", "caves"] },
      ]);
      expect(h.logs).toEqual([]);
    });

    it("the stored list survives a restart", async () => {
      const hub = partial();
      const h = setup({ dir, hubs: { "steam:4100": [hub] }, sitemap: SITEMAP });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      const file = JSON.parse(await readFile(join(dir, "progress.json"), "utf8")) as {
        games: Record<string, { guideMaps: unknown }>;
      };
      expect(file.games["example-quest"]?.guideMaps).toEqual(["town", "caves"]);
      losePage(hub);
      h.clock.t = T0 + POLL;
      await h.restart();
      await h.tickAt(POLL);
      expect(h.calls.at(-1)).toEqual({
        slug: "example-quest",
        at: POLL,
        guideMaps: ["town", "caves"],
        maps: ["town", "caves"],
      });
    });

    it.each([
      ["a page is missing", (hub: FakeHub) => losePage(hub)],
      ["the hub is unknown to the page service", (hub: FakeHub) => void (hub.texts = null)],
    ])("with no stored list and %s, nothing is read", async (_name, breakHub) => {
      const hub = partial();
      breakHub(hub);
      const h = setup({ dir, hubs: { "steam:4100": [hub] }, sitemap: SITEMAP });
      play(h, QUEST_STEAM);
      await h.run(0, POLL - TICK);
      expect(h.calls).toEqual([]);
      // One attempt, counted: the next comes an interval later, not at every tick.
      expect(h.logs).toEqual([
        { line: "mapgenie read failed", extra: { game: "example-quest", reason: "guide" } },
      ]);
      const file = JSON.parse(await readFile(join(dir, "progress.json"), "utf8")) as {
        games: Record<string, { lastAttemptAt: unknown; guideMaps: unknown }>;
      };
      expect(file.games["example-quest"]).toMatchObject({ lastAttemptAt: T0, guideMaps: null });
      await h.tickAt(POLL);
      expect(h.calls).toEqual([]);
      expect(h.logs).toHaveLength(2);
    });

    it("reads again once every page is back", async () => {
      const hub = partial();
      losePage(hub);
      const h = setup({ dir, hubs: { "steam:4100": [hub] }, sitemap: SITEMAP });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      hub.texts = QUEST_HUB.texts;
      hub.complete = true;
      await h.tickAt(POLL);
      expect(h.calls).toEqual([
        { slug: "example-quest", at: POLL, guideMaps: ["town", "caves"], maps: ["town", "caves"] },
      ]);
    });

    it("a complete load that lists none is remembered as none: the sitemap then", async () => {
      const hub: FakeHub = { ...QUEST_HUB, texts: ["# Overview"] };
      const h = setup({ dir, hubs: { "steam:4100": [hub] }, sitemap: SITEMAP });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      hub.complete = false;
      await h.tickAt(POLL);
      expect(h.calls.map((c) => [c.guideMaps, c.maps])).toEqual([
        [[], ["town", "caves", "isle"]],
        [[], ["town", "caves", "isle"]],
      ]);
    });
  });

  it("stretches the interval for many maps", async () => {
    const seven = ["a", "b", "c", "d", "e", "f", "g"];
    const big: FakeHub = {
      ...QUEST_HUB,
      texts: [`Maps: ${seven.map((m) => mapLink("example-quest", m)).join(", ")}`],
    };
    const h = setup({ dir, hubs: { "steam:4100": [big] } });
    play(h, QUEST_STEAM);
    await h.run(0, 390_000);
    await h.tickAt(419_999);
    expect(h.times("example-quest")).toEqual([0]);
    await h.tickAt(420_000);
    expect(h.times("example-quest")).toEqual([0, 420_000]);
    expect(h.calls[0]?.maps).toEqual(seven);

    const one = setup({ dir: join(root, "other"), pollMs: 120_000 });
    play(one, SAGA);
    await one.run(0, 90_000);
    await one.tickAt(119_999);
    expect(one.times("sample-saga")).toEqual([0]);
    await one.tickAt(120_000);
    expect(one.times("sample-saga")).toEqual([0, 120_000]);
  });

  it("does one final read after play stops, then nothing", async () => {
    const h = setup({ dir });
    play(h, QUEST_STEAM);
    await h.run(0, 570_000);
    expect(h.game("example-quest")?.sessionActive).toBe(true);
    stop(h, QUEST_STEAM);
    await h.tickAt(600_000);
    expect(h.game("example-quest")?.sessionActive).toBe(false);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
    await h.run(630_000, 750_000);
    await h.tickAt(779_999);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
    await h.tickAt(780_000);
    expect(h.times("example-quest")).toEqual([0, 300_000, 780_000]);
    await h.run(810_000, 780_000 + HOUR);
    expect(h.times("example-quest")).toEqual([0, 300_000, 780_000]);
    expect(h.game("example-quest")).toMatchObject({
      sessionActive: false,
      lastReadAt: T0 + 780_000,
    });
  });

  it("makes the final read once even when it fails", async () => {
    const h = setup({ dir });
    play(h, QUEST_STEAM);
    await h.tickAt(0);
    stop(h);
    h.fail.set("example-quest", new MapGenieBlocked("backoff"));
    await h.run(TICK, 2 * HOUR);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
  });

  it("the final read waits out the slug's interval", async () => {
    const h = setup({ dir });
    play(h, QUEST_STEAM);
    await h.tickAt(0);
    stop(h);
    // Due by the delay at 210000, but the last attempt was at 0.
    await h.run(TICK, HOUR);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
  });

  it("switching games ends one session and starts the next", async () => {
    const h = setup({ dir });
    h.found.set("example-quest", 10);
    play(h, QUEST_STEAM);
    await h.run(0, TICK);
    play(h, SAGA);
    await h.tickAt(60_000);
    expect(h.game("example-quest")?.sessionActive).toBe(false);
    expect(h.game("sample-saga")).toMatchObject({
      sessionActive: true,
      guide: "Sample Saga Guide",
    });
    await h.run(90_000, 390_000);
    expect(h.calls.map((c) => [c.slug, c.at])).toEqual([
      ["example-quest", 0],
      ["sample-saga", 60_000],
      // Its final read: due at 240000 by the delay, held to its interval.
      ["example-quest", 300_000],
      ["sample-saga", 360_000],
    ]);
    await h.run(420_000, 2 * HOUR);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
  });

  it("the same guide on another platform is the same session", async () => {
    const h = setup({ dir });
    h.found.set("example-quest", 10);
    play(h, QUEST_STEAM);
    await h.run(0, 120_000);
    h.found.set("example-quest", 12);
    play(h, QUEST_XBOX);
    await h.run(150_000, 330_000);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
    expect(h.game("example-quest")).toMatchObject({ sessionActive: true, sessionFound: 2 });
  });

  it("resumes the session when the game returns before the final read", async () => {
    const h = setup({ dir });
    h.found.set("example-quest", 10);
    play(h, QUEST_STEAM);
    await h.run(0, 300_000);
    stop(h, QUEST_STEAM);
    await h.run(330_000, 420_000);
    expect(h.game("example-quest")?.sessionActive).toBe(false);
    h.found.set("example-quest", 14);
    play(h, QUEST_STEAM);
    await h.tickAt(450_000);
    expect(h.game("example-quest")?.sessionActive).toBe(true);
    await h.run(480_000, 660_000);
    // The final read (due at 510000) never happened: the next is the poll at 600000.
    expect(h.times("example-quest")).toEqual([0, 300_000, 600_000]);
    expect(h.game("example-quest")?.sessionFound).toBe(4);
  });

  it("flapping between two games never reads a slug sooner than its interval", async () => {
    const h = setup({ dir });
    for (let t = 0, i = 0; t <= HOUR; t += TICK, i++) {
      play(h, i % 2 === 0 ? QUEST_STEAM : SAGA);
      await h.tickAt(t);
    }
    for (const slug of ["example-quest", "sample-saga"]) {
      const times = h.times(slug);
      expect(times.length).toBeGreaterThan(1);
      expect(times.length).toBeLessThanOrEqual(HOUR / POLL + 1);
      for (let i = 1; i < times.length; i++) {
        expect((times[i] as number) - (times[i - 1] as number)).toBeGreaterThanOrEqual(POLL);
      }
    }
  });

  it("a restart during play neither reads early nor resets session_found", async () => {
    const h = setup({ dir });
    h.found.set("example-quest", 10);
    play(h, QUEST_STEAM);
    await h.run(0, 270_000);
    h.found.set("example-quest", 13);
    await h.tickAt(300_000);
    expect(h.game("example-quest")?.sessionFound).toBe(3);

    h.clock.t = T0 + 360_000;
    await h.restart();
    expect(h.game("example-quest")).toMatchObject({ sessionActive: true, sessionFound: 3 });
    h.found.set("example-quest", 15);
    await h.run(360_000, 570_000);
    await h.tickAt(599_999);
    expect(h.times("example-quest")).toEqual([0, 300_000]);
    expect(h.game("example-quest")).toMatchObject({ sessionActive: true, sessionFound: 3 });
    await h.tickAt(600_000);
    expect(h.times("example-quest")).toEqual([0, 300_000, 600_000]);
    expect(h.game("example-quest")?.sessionFound).toBe(5);
  });

  it("a restart after play stopped makes the one final read, of the same maps", async () => {
    const h = setup({ dir, sitemap: { "example-quest": ["town", "caves", "isle"] } });
    h.found.set("example-quest", 10);
    play(h, QUEST_STEAM);
    await h.tickAt(0);
    stop(h);
    h.clock.t = T0 + 60_000;
    await h.restart();
    h.found.set("example-quest", 11);
    await h.run(60_000, 2 * HOUR);
    expect(h.calls.map((c) => [c.at, c.maps])).toEqual([
      [0, ["town", "caves"]],
      [300_000, ["town", "caves"]],
    ]);
    expect(h.game("example-quest")).toMatchObject({ sessionActive: false, sessionFound: 1 });
  });

  it("one failing game leaves the others updated and its own values unchanged", async () => {
    const h = setup({ dir });
    h.found.set("pack-one", 4);
    h.found.set("pack-two", 6);
    play(h, PACK);
    await h.tickAt(0);
    const before = h.game("pack-one");
    h.fail.set("pack-one", new MapGenieHttpError(503));
    h.found.set("pack-one", 5);
    h.found.set("pack-two", 9);
    await h.tickAt(300_000);
    expect(h.calls.map((c) => [c.slug, c.at])).toEqual([
      ["pack-one", 0],
      ["pack-two", 0],
      ["pack-one", 300_000],
      ["pack-two", 300_000],
    ]);
    expect(h.game("pack-one")).toEqual(before);
    expect(h.game("pack-two")).toMatchObject({ lastReadAt: T0 + 300_000, sessionFound: 3 });
    expect(h.logs).toEqual([
      { line: "mapgenie read failed", extra: { game: "pack-one", reason: "http" } },
    ]);
    // The failed attempt still counts against the interval.
    await h.run(330_000, 570_000);
    expect(h.times("pack-one")).toEqual([0, 300_000]);
  });

  it("names a failure by a fixed word for its error class", async () => {
    const cases: [Error, string][] = [
      [new MapGenieBlocked("forbidden"), "forbidden"],
      [new MapGenieBlocked("budget"), "budget"],
      [new MapGenieBlocked("backoff"), "backoff"],
      [new MapGenieBlocked("challenge"), "challenge"],
      [new MapGenieBlocked("state"), "state"],
      [new MapGenieSignInError("blocked"), "blocked"],
      [new MapGenieSignInError("wrong email or password"), "signin"],
      [new MapGenieHttpError(null), "network"],
      [new MapGenieHttpError(404), "http"],
      [new MapGenieShapeError("invented detail"), "shape"],
      [new Error("player.one@example.invalid"), "error"],
    ];
    const h = setup({ dir });
    play(h, QUEST_STEAM);
    for (const [i, [error]] of cases.entries()) {
      h.fail.set("example-quest", error);
      await h.tickAt(i * POLL);
    }
    expect(h.logs).toEqual(
      cases.map(([, reason]) => ({
        line: "mapgenie read failed",
        extra: { game: "example-quest", reason },
      })),
    );
    expect(h.game("example-quest")).toMatchObject({ title: null, lastReadAt: null, maps: [] });
  });

  it("session_found counts finds since the session's first read", async () => {
    const h = setup({ dir });
    const seen: number[] = [];
    play(h, QUEST_STEAM);
    for (const [i, found] of [10, 13, 15].entries()) {
      h.found.set("example-quest", found);
      await h.tickAt(i * POLL);
      seen.push(h.game("example-quest")?.sessionFound ?? NaN);
    }
    expect(seen).toEqual([0, 3, 5]);

    // The session ends and its final read sees one more find.
    stop(h);
    h.found.set("example-quest", 16);
    await h.run(630_000, 900_000);
    expect(h.times("example-quest")).toEqual([0, 300_000, 600_000, 900_000]);
    expect(h.game("example-quest")?.sessionFound).toBe(6);

    // A new session starts from nothing, and from what its own first read finds.
    play(h, QUEST_STEAM);
    await h.tickAt(930_000);
    expect(h.game("example-quest")).toMatchObject({ sessionActive: true, sessionFound: 0 });
    h.found.set("example-quest", 20);
    await h.tickAt(1_200_000);
    expect(h.game("example-quest")?.sessionFound).toBe(0);
    h.found.set("example-quest", 22);
    await h.tickAt(1_500_000);
    expect(h.game("example-quest")?.sessionFound).toBe(2);
  });

  describe("tick never rejects", () => {
    it("when mapsFor throws", async () => {
      const h = setup({ dir, mapsFor: () => Promise.reject(new MapGenieHttpError(null)) });
      play(h, QUEST_STEAM);
      await expect(h.svc.tick()).resolves.toBeUndefined();
      expect(h.logs).toEqual([
        { line: "mapgenie read failed", extra: { game: "example-quest", reason: "network" } },
      ]);
    });

    it("when pages.guideTexts throws", async () => {
      const h = setup({
        dir,
        guideTexts: () => Promise.reject(new Error("guide pages unavailable")),
      });
      play(h, PACK);
      await expect(h.svc.tick()).resolves.toBeUndefined();
      expect(h.calls).toEqual([]);
      expect(h.logs).toEqual([
        { line: "mapgenie read failed", extra: { game: "pack-one", reason: "guide" } },
        { line: "mapgenie read failed", extra: { game: "pack-two", reason: "guide" } },
      ]);
    });

    it("when the state dir is unwritable", async () => {
      await writeFile(join(root, "a-file"), "not a directory");
      const h = setup({ dir: join(root, "a-file", "mapgenie") });
      await h.svc.load();
      play(h, QUEST_STEAM);
      await expect(h.svc.tick()).resolves.toBeUndefined();
      await h.run(TICK, POLL);
      // Logged once, not per write, and the reads carry on from memory.
      expect(h.logs).toEqual([
        { line: "mapgenie progress file unreadable; starting empty" },
        { line: "mapgenie progress write failed" },
      ]);
      expect(h.times("example-quest")).toEqual([0, 300_000]);
    });

    it("when the detector or the logger throws", async () => {
      const svc = new MapGenieProgress({
        detector: {
          current: () => {
            throw new Error("detector broke");
          },
        },
        index: {
          available: () => true,
          lookup: () => [],
          mapGenieSlugs: () => [],
          tree: () => null,
        },
        pages: { guideTexts: () => Promise.resolve(null) },
        reader: {
          mapsFor: () => Promise.resolve([]),
          readGame: () => Promise.reject(new Error("unused")),
        },
        http: { counters: () => [], budgetExhausted: () => false, challengeBlocked: () => false },
        account: { signInBlocked: () => false },
        stateDir: dir,
        pollMs: POLL,
        finalDelayMs: FINAL,
        log: () => {
          throw new Error("logger broke");
        },
      });
      await expect(svc.tick()).resolves.toBeUndefined();
    });
  });

  it("a tick that finds a read in flight starts nothing", async () => {
    let release: ((maps: string[]) => void) | null = null;
    const h = setup({
      dir,
      mapsFor: () => new Promise<string[]>((resolve) => (release = resolve)),
    });
    play(h, QUEST_STEAM);
    const first = h.svc.tick();
    await vi.waitFor(() => expect(release).not.toBeNull());
    h.clock.t = T0 + HOUR;
    stop(h);
    await h.svc.tick();
    expect(h.game("example-quest")?.sessionActive).toBe(true);
    (release as unknown as (maps: string[]) => void)(["town"]);
    await first;
    expect(h.calls.map((c) => c.maps)).toEqual([["town"]]);
  });

  describe("while the guide index is not built", () => {
    it("a loaded active session stays active and nothing is read", async () => {
      const h = setup({ dir });
      h.found.set("example-quest", 10);
      play(h, QUEST_STEAM);
      await h.run(0, 270_000);
      h.found.set("example-quest", 13);
      await h.tickAt(300_000);

      h.clock.t = T0 + 360_000;
      await h.restart();
      h.index.built = false;
      const saved = await readFile(join(dir, "progress.json"), "utf8");
      await h.run(360_000, 960_000);
      expect(h.times("example-quest")).toEqual([0, 300_000]);
      // The session is kept (the file still says so) but is not reported while nothing can end it.
      expect(h.game("example-quest")).toMatchObject({ sessionActive: false, sessionFound: 3 });
      expect(renderMapGenieMetrics(h.svc.snapshot())).toContain(
        'game_companion_mapgenie_session_active{game="example-quest"} 0',
      );
      expect(await readFile(join(dir, "progress.json"), "utf8")).toBe(saved);
      expect(JSON.parse(saved)).toMatchObject({
        games: { "example-quest": { sessionActive: true } },
      });
    });

    it("the session continues once it is built, with no reset and no early read", async () => {
      const h = setup({ dir });
      h.found.set("example-quest", 10);
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      h.clock.t = T0 + 60_000;
      await h.restart();
      h.index.built = false;
      await h.run(60_000, 120_000);
      h.index.built = true;
      h.found.set("example-quest", 14);
      await h.run(150_000, 270_000);
      await h.tickAt(299_999);
      expect(h.times("example-quest")).toEqual([0]);
      expect(h.game("example-quest")).toMatchObject({ sessionActive: true, sessionFound: 0 });
      await h.tickAt(300_000);
      expect(h.times("example-quest")).toEqual([0, 300_000]);
      expect(h.game("example-quest")).toMatchObject({
        sessionActive: true,
        sessionFound: 4,
        guide: "Example Quest Guide",
      });
    });

    it("a final read whose time has passed waits for the index", async () => {
      const h = setup({ dir });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      stop(h);
      await h.tickAt(TICK);
      h.index.built = false;
      await h.run(2 * TICK, HOUR);
      expect(h.times("example-quest")).toEqual([0]);
      h.index.built = true;
      await h.tickAt(HOUR + TICK);
      expect(h.times("example-quest")).toEqual([0, HOUR + TICK]);
      await h.run(HOUR + 2 * TICK, 3 * HOUR);
      expect(h.times("example-quest")).toEqual([0, HOUR + TICK]);
    });

    it("a game being played is not read", async () => {
      const h = setup({ dir });
      h.index.built = false;
      play(h, QUEST_STEAM);
      await h.run(0, 600_000);
      expect(h.calls).toEqual([]);
      expect(h.svc.snapshot().games).toEqual([]);
    });
  });

  describe("across a restart", () => {
    type Saved = { games: Record<string, Record<string, unknown>> };
    const saved = async (): Promise<Saved> =>
      JSON.parse(await readFile(join(dir, "progress.json"), "utf8")) as Saved;

    it("a failed read still holds the next one off for the interval", async () => {
      const h = setup({ dir });
      play(h, QUEST_STEAM);
      h.fail.set("example-quest", new MapGenieHttpError(503));
      await h.tickAt(0);
      expect(h.times("example-quest")).toEqual([0]);

      h.clock.t = T0 + 60_000;
      await h.restart();
      h.fail.clear();
      await h.run(60_000, 270_000);
      await h.tickAt(299_999);
      expect(h.times("example-quest")).toEqual([0]);
      await h.tickAt(300_000);
      expect(h.times("example-quest")).toEqual([0, 300_000]);
    });

    it("the attempt is on disk before anything is asked of Map Genie", async () => {
      let release: ((maps: string[]) => void) | null = null;
      const h = setup({
        dir,
        mapsFor: () => new Promise<string[]>((resolve) => (release = resolve)),
      });
      play(h, QUEST_STEAM);
      const first = h.svc.tick();
      await vi.waitFor(() => expect(release).not.toBeNull());
      expect((await saved()).games["example-quest"]).toMatchObject({
        lastAttemptAt: T0,
        lastReadAt: null,
        sessionActive: true,
      });
      (release as unknown as (maps: string[]) => void)(["town"]);
      await first;
    });

    it("after play stopped, the one final read still comes at its time", async () => {
      const h = setup({ dir });
      h.found.set("example-quest", 10);
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      stop(h);
      // The ending is saved here: the final read is due 180 s on, at 450000.
      await h.tickAt(270_000);
      expect((await saved()).games["example-quest"]).toMatchObject({
        sessionActive: false,
        finalDueAt: T0 + 450_000,
      });

      h.clock.t = T0 + 420_000;
      await h.restart();
      h.found.set("example-quest", 12);
      await h.tickAt(420_000);
      await h.tickAt(449_999);
      expect(h.times("example-quest")).toEqual([0]);
      await h.tickAt(450_000);
      expect(h.times("example-quest")).toEqual([0, 450_000]);
      await h.run(480_000, 3 * HOUR);
      expect(h.times("example-quest")).toEqual([0, 450_000]);
      expect(h.game("example-quest")).toMatchObject({ sessionActive: false, sessionFound: 2 });
    });

    it("playing again before the final read resumes the session", async () => {
      const h = setup({ dir });
      h.found.set("example-quest", 10);
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      stop(h);
      await h.tickAt(TICK);

      h.clock.t = T0 + 60_000;
      await h.restart();
      h.found.set("example-quest", 14);
      play(h, QUEST_STEAM);
      await h.tickAt(60_000);
      expect(h.game("example-quest")).toMatchObject({ sessionActive: true, sessionFound: 0 });
      expect((await saved()).games["example-quest"]).toMatchObject({
        sessionActive: true,
        baseline: 10,
        finalDueAt: null,
      });
      await h.run(90_000, 270_000);
      await h.tickAt(299_999);
      expect(h.times("example-quest")).toEqual([0]);
      await h.tickAt(300_000);
      expect(h.times("example-quest")).toEqual([0, 300_000]);
      expect(h.game("example-quest")?.sessionFound).toBe(4);
    });
  });

  it("play stopping during one slug's read leaves the next to its final read", async () => {
    const flip = { on: false };
    const h: Harness = setup({
      dir,
      mapsFor: (slug, guideMaps) => {
        if (flip.on && slug === "pack-one") stop(h);
        return Promise.resolve(guideMaps);
      },
    });
    play(h, PACK);
    await h.tickAt(0);
    flip.on = true;
    await h.tickAt(300_000);
    // pack-one was read while it was played; by pack-two's turn nothing was.
    expect(h.calls.map((c) => [c.slug, c.at])).toEqual([
      ["pack-one", 0],
      ["pack-two", 0],
      ["pack-one", 300_000],
    ]);
    flip.on = false;
    // Both end at 330000: final reads due at 510000, pack-one's held to its interval.
    await h.run(330_000, 480_000);
    await h.tickAt(509_999);
    expect(h.times("pack-two")).toEqual([0]);
    expect(h.game("pack-two")?.sessionActive).toBe(false);
    await h.run(510_000, 3 * HOUR);
    expect(h.times("pack-two")).toEqual([0, 510_000]);
    expect(h.times("pack-one")).toEqual([0, 300_000, 600_000]);
  });

  it("keeps values across a restart", async () => {
    const h = setup({ dir });
    h.found.set("pack-one", 4);
    h.found.set("pack-two", 6);
    play(h, PACK);
    await h.run(0, POLL);
    const before = h.svc.snapshot().games;
    expect(before).toHaveLength(2);
    await h.restart();
    expect(h.svc.snapshot().games).toEqual(before);
  });

  it("writes the state file privately and leaves no temp file", async () => {
    const h = setup({ dir });
    await writeFile(join(root, "placeholder"), "");
    await mkdir(dir, { recursive: true });
    await writeFile(join(dir, "progress.json.123.1.tmp"), "{");
    await h.svc.load();
    play(h, QUEST_STEAM);
    await h.tickAt(0);
    expect((await stat(dir)).mode & 0o777).toBe(0o700);
    expect((await stat(join(dir, "progress.json"))).mode & 0o777).toBe(0o600);
    expect(await readdir(dir)).toEqual(["progress.json"]);
    const saved = JSON.parse(await readFile(join(dir, "progress.json"), "utf8")) as {
      games: Record<string, Record<string, unknown>>;
    };
    expect(saved.games["example-quest"]).toMatchObject({
      title: "Title of example-quest",
      guide: "Example Quest Guide",
      lastReadAt: T0,
      lastAttemptAt: T0,
      mapCount: 2,
      sessionActive: true,
      baseline: 0,
      sessionFound: 0,
      finalDueAt: null,
    });
  });

  it("records the guide title", async () => {
    const h = setup({ dir });
    play(h, PACK);
    await h.tickAt(0);
    expect(h.game("pack-one")?.guide).toBe("Example Collection");
    expect(h.game("pack-two")?.guide).toBe("Example Collection");
    expect(h.game("pack-one")?.title).toBe("Title of pack-one");
  });

  it("records the first hub that lists a slug", async () => {
    const second: FakeHub = { ...QUEST_HUB, hubId: "hub-quest-2", title: "Second Guide" };
    const h = setup({ dir, hubs: { "steam:4100": [QUEST_HUB, second] } });
    play(h, QUEST_STEAM);
    await h.tickAt(0);
    expect(h.times("example-quest")).toEqual([0]);
    expect(h.game("example-quest")?.guide).toBe("Example Quest Guide");
  });

  describe("needs", () => {
    const table = (...rows: string[]): string =>
      [
        "# Collectibles",
        "",
        "## Filters for Achievements",
        "",
        "| Achievement | Needs | Map Genie filter | On the map |",
        "|---|---|---|---|",
        ...rows,
      ].join("\n");
    const CHESTS = "| Chest Raider | 50 of the 80 chests | Chests | 80 ✓ |";
    const RELICS = "| 100%: Relic Sets | 2 complete relic sets | Relics | 4 |";
    const NOT_ON_MAP = "| Cartographer | Every region | None | n/a: no filter |";
    const withTable = (hub: FakeHub, ...rows: string[]): FakeHub => ({
      ...hub,
      texts: [...(hub.texts ?? []), table(...rows)],
    });
    const QUEST_NEEDS = withTable(QUEST_HUB, CHESTS, RELICS, NOT_ON_MAP);
    const chests = (need: number | null = 50) => ({
      achievement: "Chest Raider",
      scope: "achievement",
      needs: need === 60 ? "60 of the 80 chests" : "50 of the 80 chests",
      need,
      filters: [
        { map: "caves", group: "Loot", filter: "Chests" },
        { map: "town", group: "Loot", filter: "Chests" },
      ],
    });
    const relics = {
      achievement: "Relic Sets",
      scope: "100%",
      needs: "2 complete relic sets",
      need: null,
      filters: [
        { map: "caves", group: "Loot", filter: "Relics" },
        { map: "town", group: "Loot", filter: "Relics" },
      ],
    };

    it("reads a guide's table when its pages load, without asking Map Genie", async () => {
      const h = setup({ dir, hubs: { "steam:4100": [QUEST_NEEDS] } });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      expect(h.game("example-quest")?.needs).toEqual([]);
      h.loaded(QUEST_NEEDS);
      expect(h.calls).toHaveLength(1);
      expect(h.game("example-quest")?.needs).toEqual([chests(), relics]);
      // The metrics carry the rows.
      const text = renderMapGenieMetrics(h.svc.snapshot());
      expect(text).toContain(
        'game_companion_mapgenie_need{game="example-quest",guide="Example Quest Guide",achievement="Chest Raider",scope="achievement"} 50\n',
      );
      expect(text).toContain(
        'game_companion_mapgenie_need_info{game="example-quest",achievement="Relic Sets",scope="100%",needs="2 complete relic sets"} 1\n',
      );
    });

    it("takes a table loaded before the session started", async () => {
      const h = setup({ dir, hubs: { "steam:4100": [QUEST_NEEDS] } });
      h.loaded(QUEST_NEEDS);
      expect(h.svc.snapshot().games).toEqual([]);
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      expect(h.game("example-quest")?.needs).toEqual([chests(), relics]);
    });

    it("is re-read on each load, and kept when a load is missing a page", async () => {
      const h = setup({ dir, hubs: { "steam:4100": [QUEST_NEEDS] } });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      h.loaded(QUEST_NEEDS);
      const edited = withTable(QUEST_HUB, CHESTS.replace("50 of", "60 of"));
      h.loaded(edited, false);
      expect(h.game("example-quest")?.needs).toEqual([chests(), relics]);
      h.loaded(edited);
      expect(h.game("example-quest")?.needs).toEqual([chests(60)]);
    });

    it("has no rows without the table, and logs that once per change", async () => {
      const h = setup({ dir, hubs: { "steam:4100": [QUEST_NEEDS] } });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      h.loaded(QUEST_HUB);
      h.loaded(QUEST_HUB);
      expect(h.game("example-quest")?.needs).toEqual([]);
      const noTable: FakeHub = { ...QUEST_HUB, texts: ["## Filters for Achievements\n\nSoon."] };
      h.loaded(noTable);
      h.loaded(noTable);
      h.loaded(QUEST_NEEDS);
      expect(h.game("example-quest")?.needs).toHaveLength(2);
      h.loaded(QUEST_HUB);
      expect(h.game("example-quest")?.needs).toEqual([]);
      const line = "mapgenie needs unavailable";
      expect(h.logs).toEqual([
        { line, extra: { game: "example-quest", reason: "page" } },
        { line, extra: { game: "example-quest", reason: "table" } },
        { line, extra: { game: "example-quest", reason: "page" } },
      ]);
    });

    it("keeps the rows across a restart", async () => {
      const h = setup({ dir, hubs: { "steam:4100": [QUEST_NEEDS] } });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      stop(h);
      await h.tickAt(TICK);
      h.loaded(QUEST_NEEDS);
      // Written by the next tick, though nothing else changed.
      await h.tickAt(2 * TICK);
      await h.restart();
      expect(h.game("example-quest")?.needs).toEqual([chests(), relics]);
    });

    it("takes the rows only from the guide the game was played through", async () => {
      const other: FakeHub = withTable(
        { ...QUEST_HUB, hubId: "hub-other", title: "Another Guide" },
        "| Other | 9 of 9 | Chests | 80 |",
      );
      const h = setup({ dir, hubs: { "steam:4100": [QUEST_NEEDS], "steam:4200": [other] } });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      h.loaded(other);
      expect(h.game("example-quest")?.needs).toEqual([]);
      h.loaded(QUEST_NEEDS);
      expect(h.game("example-quest")?.needs).toHaveLength(2);
      // After a restart the game's guide title decides.
      stop(h);
      await h.tickAt(TICK);
      await h.restart();
      h.loaded(other);
      expect(h.game("example-quest")?.needs).toHaveLength(2);
      h.loaded(withTable(QUEST_HUB, CHESTS));
      expect(h.game("example-quest")?.needs).toEqual([chests()]);
    });

    it("gives each game of a guide with several only the rows it can count", async () => {
      const pack = withTable(PACK_HUB, CHESTS, "| Gem Hunter | 5 gems | Gems | 5 |", NOT_ON_MAP);
      const h = setup({ dir, hubs: { "steam:4700": [pack] } });
      play(h, PACK);
      await h.tickAt(0);
      await h.tickAt(60_000);
      h.loaded(pack);
      for (const slug of ["pack-one", "pack-two"]) {
        expect(h.game(slug)?.needs.map((n) => n.achievement)).toEqual(["Chest Raider"]);
      }
      expect(h.game("pack-one")?.needs[0]?.filters).toEqual([
        { map: "field", group: "Loot", filter: "Chests" },
      ]);
    });

    it("never throws from a load, and logs a failure", async () => {
      const h = setup({ dir, hubs: { "steam:4100": [QUEST_NEEDS] } });
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      h.index.broken = true;
      expect(() => h.loaded(QUEST_NEEDS)).not.toThrow();
      expect(h.logs).toEqual([{ line: "mapgenie needs failed" }]);
      expect(h.game("example-quest")?.needs).toEqual([]);
    });

    it("ignores a load of a guide with no Map Genie game", async () => {
      const h = setup({ dir });
      h.loaded(withTable(PLAIN_HUB, CHESTS));
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      expect(h.game("example-quest")?.needs).toEqual([]);
      expect(h.logs).toEqual([]);
    });
  });

  it("snapshot carries the health flags", async () => {
    const h = setup({ dir });
    expect(h.svc.snapshot()).toEqual({
      games: [],
      requests: [{ kind: "user", result: "ok", value: 0 }],
      signinBlocked: false,
      challengeBlocked: false,
      budgetExhausted: false,
    });
    h.health.signin = true;
    expect(h.svc.snapshot()).toMatchObject({ signinBlocked: true, challengeBlocked: false });
    h.health.challenge = true;
    h.health.budget = true;
    expect(h.svc.snapshot()).toMatchObject({
      signinBlocked: true,
      challengeBlocked: true,
      budgetExhausted: true,
    });
  });

  it("start ticks at once and stop ends the ticking", async () => {
    const h = setup({ dir });
    play(h, QUEST_STEAM);
    h.svc.start();
    h.svc.start();
    await vi.waitFor(() => expect(h.calls).toHaveLength(1));
    h.svc.stop();
    h.svc.stop();
  });

  describe("load", () => {
    const state = (over: Record<string, unknown> = {}): Record<string, unknown> => ({
      title: "Example Quest",
      guide: "Example Quest Guide",
      maps: progress(["town"], 12),
      lastReadAt: T0 - 60_000,
      lastAttemptAt: T0 - 60_000,
      mapCount: 1,
      sessionActive: false,
      baseline: 10,
      sessionFound: 2,
      finalDueAt: null,
      ...over,
    });
    const without = (key: string): Record<string, unknown> => {
      const s = state();
      delete s[key];
      return s;
    };
    const write = async (text: string): Promise<void> => {
      await mkdir(dir, { recursive: true });
      await writeFile(join(dir, "progress.json"), text);
    };
    const slugs = (h: Harness): string[] => h.svc.snapshot().games.map((g) => g.game);

    it("starts empty without a file, and says nothing", async () => {
      const h = setup({ dir });
      await h.svc.load();
      expect(h.svc.snapshot().games).toEqual([]);
      expect(h.logs).toEqual([]);
    });

    it.each([
      ["not JSON", "{ nope"],
      ["not an object", "[1, 2]"],
      ["without games", '{"version": 1}'],
      ["with games of the wrong type", '{"games": [1]}'],
    ])("starts fresh from a file that is %s", async (_name, text) => {
      await write(text);
      const h = setup({ dir });
      await h.svc.load();
      expect(h.svc.snapshot().games).toEqual([]);
      expect(h.logs).toEqual([{ line: "mapgenie progress file unreadable; starting empty" }]);
      // The file is replaced by the next write.
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      await h.restart();
      expect(slugs(h)).toEqual(["example-quest"]);
    });

    it.each([
      ["a list of map slugs", ["town", "caves"], ["town", "caves"]],
      ["an empty list", [], []],
      ["missing, as in a file of an earlier version", undefined, null],
      ["not a list", "town", null],
      ["a list with something that is not a map slug", ["town", "../login"], null],
    ])("keeps the slug when guideMaps is %s", async (_name, stored, kept) => {
      const entry = state({ sessionActive: true, lastAttemptAt: T0 - POLL });
      if (stored !== undefined) entry.guideMaps = stored;
      await write(JSON.stringify({ games: { "example-quest": entry } }));
      const hub: FakeHub = { ...QUEST_HUB, complete: false };
      const h = setup({ dir, hubs: { "steam:4100": [hub] } });
      await h.svc.load();
      expect(slugs(h)).toEqual(["example-quest"]);
      play(h, QUEST_STEAM);
      await h.tickAt(0);
      // With a page missing, only a stored list is read from.
      expect(h.calls.map((c) => c.guideMaps)).toEqual(kept === null ? [] : [kept]);
    });

    it("keeps the stored rows, and drops rows of the wrong shape", async () => {
      const good = {
        achievement: "Chest Raider",
        scope: "achievement",
        needs: "50 of the 80 chests",
        count: 50,
        filterCell: "Chests",
      };
      const needs: unknown[] = [
        good,
        { ...good, achievement: "Hundred", scope: "100%", count: null },
        { ...good, achievement: "" },
        { ...good, achievement: "Bad scope", scope: "all" },
        { ...good, achievement: "Half", count: 1.5 },
        { ...good, achievement: "Zero", count: 0 },
        { ...good, achievement: "Text count", count: "50" },
        { ...good, achievement: "No cell", filterCell: undefined },
        { ...good, achievement: "Number needs", needs: 5 },
        "not a row",
        null,
      ];
      await write(
        JSON.stringify({
          games: {
            "example-quest": state({ needs, needsShared: false }),
            "no-needs": state(),
            "needs-not-list": state({ needs: "rows", needsShared: "yes" }),
          },
        }),
      );
      const h = setup({ dir });
      await h.svc.load();
      expect(slugs(h)).toEqual(["example-quest", "no-needs", "needs-not-list"]);
      expect(h.game("example-quest")?.needs.map((n) => [n.achievement, n.scope, n.need])).toEqual([
        ["Chest Raider", "achievement", null],
        ["Hundred", "100%", null],
      ]);
      expect(h.game("example-quest")?.needs[0]?.filters).toEqual([
        { map: "town", group: "Loot", filter: "Chests" },
      ]);
      expect(h.game("no-needs")?.needs).toEqual([]);
      expect(h.game("needs-not-list")?.needs).toEqual([]);
      expect(h.logs).toEqual([]);
    });

    it("starts fresh from a file it cannot read", async () => {
      await mkdir(join(dir, "progress.json"), { recursive: true });
      const h = setup({ dir });
      await h.svc.load();
      expect(h.svc.snapshot().games).toEqual([]);
      expect(h.logs).toEqual([{ line: "mapgenie progress file unreadable; starting empty" }]);
    });

    it("drops a slug entry whose numbers are missing or not finite", async () => {
      const games: Record<string, unknown> = {
        "good-game": state(),
        "nulls-allowed": state({ lastReadAt: null, lastAttemptAt: null, baseline: null }),
        "no-last-read": without("lastReadAt"),
        "no-last-attempt": without("lastAttemptAt"),
        "no-map-count": without("mapCount"),
        "no-baseline": without("baseline"),
        "no-session-found": without("sessionFound"),
        "no-final-due": without("finalDueAt"),
        "null-session-found": state({ sessionFound: null }),
        "text-session-found": state({ sessionFound: "2" }),
        "text-last-read": state({ lastReadAt: "yesterday" }),
        "zero-map-count": state({ mapCount: 0 }),
        "half-map-count": state({ mapCount: 1.5 }),
        "text-active": state({ sessionActive: "yes" }),
        "number-title": state({ title: 7 }),
        "no-maps": without("maps"),
        "not-a-record": 5,
        "Bad Slug": state(),
      };
      // JSON has no NaN or Infinity, but a number too big to hold parses as Infinity.
      const text = JSON.stringify({ games }).replace(
        '"good-game":',
        `"huge-last-read":${JSON.stringify(state({ lastReadAt: "HUGE" })).replace('"HUGE"', "1e999")},"good-game":`,
      );
      await write(text);
      const h = setup({ dir });
      await h.svc.load();
      expect(slugs(h)).toEqual(["good-game", "nulls-allowed"]);
      expect(h.game("good-game")).toEqual({
        game: "good-game",
        title: "Example Quest",
        guide: "Example Quest Guide",
        maps: progress(["town"], 12),
        lastReadAt: T0 - 60_000,
        sessionActive: false,
        sessionFound: 2,
        needs: [],
      });
      expect(h.logs).toEqual([]);
    });

    it("drops a map or filter of the wrong shape and keeps the rest", async () => {
      const good = progress(["town"], 12)[0] as MapProgress;
      const filter = good.filters[0];
      const withheld = good.withheld[0];
      const maps: unknown[] = [
        {
          map: "town",
          filters: [
            filter,
            { ...filter, filter: "Half", found: 1.5 },
            { ...filter, filter: "Null total", total: null },
            { ...filter, filter: "Text found", found: "3" },
            { ...filter, group: null },
            { ...filter, filter: 9 },
            { ...filter, filter: "No tracked", tracked: undefined },
            { ...filter, filter: "Text preset", inPreset: "no" },
            "not a filter",
            null,
          ],
          withheld: [
            withheld,
            { ...withheld, filter: "Null count", count: null },
            { ...withheld, filter: "Half count", count: 0.5 },
            { ...withheld, group: 3 },
            { group: "Loot", filter: "No count" },
            7,
          ],
          mismatches: "many",
        },
        { ...good, map: 7 },
        { ...good, map: "no-filters", filters: null },
        { ...good, map: "no-withheld", withheld: "none" },
        null,
        { ...good, map: "caves" },
      ];
      await write(JSON.stringify({ games: { "example-quest": state({ maps }) } }));
      const h = setup({ dir });
      await h.svc.load();
      expect(h.game("example-quest")?.maps).toEqual([good, { ...good, map: "caves" }]);

      const text = renderMapGenieMetrics(h.svc.snapshot());
      expect(text).not.toMatch(/undefined|NaN|null|Infinity/);
      for (const line of text.split("\n")) {
        if (line === "" || line.startsWith("#")) continue;
        expect(line).toMatch(/^[a-z_]+(?:\{.*\})? -?\d+$/);
      }
    });

    it("a final read with no hub and no stored maps is dropped, not read from the sitemap", async () => {
      const never = state({ sessionActive: true, title: null, lastReadAt: null, maps: [] });
      await write(JSON.stringify({ games: { "example-quest": never } }));
      const asked: string[] = [];
      const h = setup({
        dir,
        sitemap: { "example-quest": ["town", "caves", "isle"] },
        mapsFor: (slug) => {
          asked.push(slug);
          return Promise.resolve(["town", "caves", "isle"]);
        },
      });
      await h.svc.load();
      await h.run(0, HOUR);
      expect(asked).toEqual([]);
      expect(h.calls).toEqual([]);
      expect(h.logs).toEqual([]);
      expect(h.game("example-quest")).toMatchObject({ sessionActive: false, lastReadAt: null });
      const file = JSON.parse(await readFile(join(dir, "progress.json"), "utf8")) as {
        games: Record<string, Record<string, unknown>>;
      };
      expect(file.games["example-quest"]).toMatchObject({
        finalDueAt: null,
        lastAttemptAt: T0 - 60_000,
      });
    });

    it("a loaded session that is no longer played gets its final read", async () => {
      await write(JSON.stringify({ games: { "example-quest": state({ sessionActive: true }) } }));
      const h = setup({ dir });
      await h.svc.load();
      h.found.set("example-quest", 13);
      await h.run(0, HOUR);
      // Due by the delay at 180000, but its last attempt was at -60000: held to 240000.
      expect(h.times("example-quest")).toEqual([240_000]);
      expect(h.calls[0]?.guideMaps).toEqual(["town"]);
      expect(h.game("example-quest")).toMatchObject({ sessionActive: false, sessionFound: 3 });
    });
  });
});
