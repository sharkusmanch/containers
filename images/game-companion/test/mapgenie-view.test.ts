import { describe, expect, it } from "vitest";
import type { GameSnapshot, MapGenieSnapshot } from "../src/server/mapgenie-metrics.js";
import type { FilterCount, MapProgress } from "../src/server/mapgenie-parse.js";
import { mapgenieView } from "../src/server/mapgenie-view.js";

// Everything here is invented: the games, their maps and the finds.
const filter = (
  group: string,
  name: string,
  found: number,
  total: number,
  flags: { tracked?: boolean; inPreset?: boolean } = {},
): FilterCount => ({
  group,
  filter: name,
  found,
  total,
  tracked: flags.tracked ?? false,
  inPreset: flags.inPreset ?? false,
});

const map = (name: string, filters: FilterCount[]): MapProgress => ({
  map: name,
  filters,
  withheld: [{ group: "Loot", filter: "Relics", count: 2 }],
  mismatches: 1,
});

const game = (slug: string, over: Partial<GameSnapshot> = {}): GameSnapshot => ({
  game: slug,
  title: "Example Quest",
  guide: "Example Quest Guide",
  maps: [],
  lastReadAt: null,
  sessionActive: false,
  sessionFound: 0,
  needs: [],
  ...over,
});

const snapshot = (
  games: GameSnapshot[],
  over: Partial<MapGenieSnapshot> = {},
): MapGenieSnapshot => ({
  games,
  requests: [{ kind: "user", result: "ok", value: 3 }],
  signinBlocked: false,
  challengeBlocked: false,
  budgetExhausted: false,
  ...over,
});

describe("mapgenieView", () => {
  it("is unconfigured, unblocked and empty without a snapshot", () => {
    expect(mapgenieView(null, ["example-quest"])).toEqual({
      configured: false,
      blocked: null,
      games: [],
    });
  });

  it("sums a game's maps by group and filter, with tracked and inPreset OR-ed", () => {
    const view = mapgenieView(
      snapshot([
        game("example-quest", {
          maps: [
            map("town", [
              filter("Loot", "Chests", 3, 10, { tracked: true }),
              filter("Loot", "Keys", 1, 4),
            ]),
            map("caves", [
              filter("Loot", "Chests", 2, 5, { inPreset: true }),
              filter("Loot", "Keys", 0, 2),
            ]),
          ],
        }),
      ]),
      ["example-quest"],
    );
    expect(view.configured).toBe(true);
    expect(view.games).toHaveLength(1);
    expect(view.games[0]?.filters).toEqual([
      { group: "Loot", filter: "Chests", found: 5, total: 15, tracked: true, inPreset: true },
      { group: "Loot", filter: "Keys", found: 1, total: 6, tracked: false, inPreset: false },
    ]);
  });

  it("keeps the same filter name in two groups apart", () => {
    const view = mapgenieView(
      snapshot([
        game("example-quest", {
          maps: [
            map("town", [filter("Loot", "Hidden", 1, 2), filter("Quests", "Hidden", 4, 8)]),
            map("caves", [filter("Quests", "Hidden", 1, 1)]),
          ],
        }),
      ]),
      ["example-quest"],
    );
    expect(view.games[0]?.filters).toEqual([
      { group: "Loot", filter: "Hidden", found: 1, total: 2, tracked: false, inPreset: false },
      { group: "Quests", filter: "Hidden", found: 5, total: 9, tracked: false, inPreset: false },
    ]);
  });

  it("does not merge pairs whose joined text is the same", () => {
    const view = mapgenieView(
      snapshot([
        game("example-quest", {
          maps: [map("town", [filter("a", "b c", 1, 1), filter("a b", "c", 2, 2)])],
        }),
      ]),
      ["example-quest"],
    );
    expect(view.games[0]?.filters).toHaveLength(2);
  });

  it("sorts the filters by group, then by filter", () => {
    const view = mapgenieView(
      snapshot([
        game("example-quest", {
          maps: [
            map("town", [
              filter("Quests", "Side", 0, 1),
              filter("Loot", "Keys", 0, 1),
              filter("Quests", "Main", 0, 1),
            ]),
            map("caves", [filter("Loot", "Chests", 0, 1), filter("Enemies", "Bosses", 0, 1)]),
          ],
        }),
      ]),
      ["example-quest"],
    );
    expect(view.games[0]?.filters.map((f) => `${f.group}/${f.filter}`)).toEqual([
      "Enemies/Bosses",
      "Loot/Chests",
      "Loot/Keys",
      "Quests/Main",
      "Quests/Side",
    ]);
  });

  it("gives the last read as ISO 8601, and null before any read", () => {
    const at = Date.UTC(2026, 10, 5, 12, 30, 15);
    const view = mapgenieView(
      snapshot([game("example-quest", { lastReadAt: at }), game("sample-saga")]),
      ["example-quest", "sample-saga"],
    );
    expect(view.games.map((g) => g.lastReadAt)).toEqual(["2026-11-05T12:30:15.000Z", null]);
  });

  it("gives null for a last read that is no date", () => {
    const view = mapgenieView(
      snapshot([
        game("example-quest", { lastReadAt: Number.NaN }),
        game("sample-saga", { lastReadAt: 9e15 }),
      ]),
      ["example-quest", "sample-saga"],
    );
    expect(view.games.map((g) => g.lastReadAt)).toEqual([null, null]);
  });

  it("carries the game's title and session, and nothing else of the snapshot", () => {
    const view = mapgenieView(
      snapshot([
        game("example-quest", { sessionActive: true, sessionFound: 7 }),
        game("sample-saga", { title: null }),
      ]),
      ["example-quest", "sample-saga"],
    );
    expect(view).toEqual({
      configured: true,
      blocked: null,
      games: [
        {
          game: "example-quest",
          title: "Example Quest",
          lastReadAt: null,
          sessionActive: true,
          sessionFound: 7,
          filters: [],
          needs: [],
        },
        {
          game: "sample-saga",
          title: null,
          lastReadAt: null,
          sessionActive: false,
          sessionFound: 0,
          filters: [],
          needs: [],
        },
      ],
    });
  });

  it("carries the guide's rows as the snapshot resolved them", () => {
    const needs: GameSnapshot["needs"] = [
      {
        achievement: "Treasure Hunter",
        scope: "achievement",
        needs: "40 of the 50 chests",
        need: 40,
        filters: [
          { map: "caves", group: "Loot", filter: "Chests" },
          { map: "town", group: "Loot", filter: "Chests" },
        ],
      },
      {
        achievement: "Card Sets",
        scope: "100%",
        needs: "3 complete sets",
        need: null,
        filters: [],
      },
    ];
    const view = mapgenieView(snapshot([game("example-quest", { needs })]), ["example-quest"]);
    expect(view.games[0]?.needs).toEqual(needs);
  });

  it("lists every given slug in order, with an empty entry for one the snapshot lacks", () => {
    const view = mapgenieView(
      snapshot([game("pack-one"), game("example-quest"), game("pack-two")]),
      ["pack-two", "never-read", "pack-one"],
    );
    expect(view.games.map((g) => g.game)).toEqual(["pack-two", "never-read", "pack-one"]);
    expect(view.games[1]).toEqual({
      game: "never-read",
      title: null,
      lastReadAt: null,
      sessionActive: false,
      sessionFound: 0,
      filters: [],
      needs: [],
    });
  });

  it("lists a guide's game before anything was read at all", () => {
    expect(mapgenieView(snapshot([]), ["example-quest"])).toEqual({
      configured: true,
      blocked: null,
      games: [
        {
          game: "example-quest",
          title: null,
          lastReadAt: null,
          sessionActive: false,
          sessionFound: 0,
          filters: [],
          needs: [],
        },
      ],
    });
  });

  it("lists no game without a snapshot, whatever the slugs", () => {
    expect(mapgenieView(null, ["example-quest"]).games).toEqual([]);
  });

  it("lists no game for a guide with no slugs", () => {
    expect(mapgenieView(snapshot([game("example-quest")]), [])).toEqual({
      configured: true,
      blocked: null,
      games: [],
    });
  });

  it("reports the first block that holds: sign-in, then challenge, then budget", () => {
    const blocked = (s: boolean, c: boolean, b: boolean) =>
      mapgenieView(snapshot([], { signinBlocked: s, challengeBlocked: c, budgetExhausted: b }), [])
        .blocked;
    expect(blocked(false, false, false)).toBeNull();
    expect(blocked(true, true, true)).toBe("signin");
    expect(blocked(true, false, false)).toBe("signin");
    expect(blocked(false, true, true)).toBe("challenge");
    expect(blocked(false, true, false)).toBe("challenge");
    expect(blocked(false, false, true)).toBe("budget");
  });

  it("leaves the snapshot as it was", () => {
    const snap = snapshot([
      game("example-quest", {
        maps: [
          map("town", [filter("Loot", "Keys", 1, 4), filter("Loot", "Chests", 3, 10)]),
          map("caves", [filter("Loot", "Chests", 2, 5)]),
        ],
      }),
    ]);
    const before = structuredClone(snap);
    mapgenieView(snap, ["example-quest"]);
    expect(snap).toEqual(before);
  });
});
