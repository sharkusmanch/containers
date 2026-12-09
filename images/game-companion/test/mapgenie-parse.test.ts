import { describe, expect, it } from "vitest";
import {
  CHALLENGE,
  MapGenieShapeError,
  choosePreset,
  countMap,
  loginToken,
  parseMapData,
  parseMapPage,
  parseSitemap,
  parseUserData,
  type MapCategory,
  type MapMarkers,
  type MapPage,
  type UserData,
} from "../src/server/mapgenie-parse.js";

const loc = (path: string): string => `<url><loc>https://mapgenie.io/${path}</loc></url>`;

function mapPageHtml(mapData: unknown, game: unknown = { id: 7, title: "Example Quest" }): string {
  return [
    "<html><head><script>",
    `window.game = ${JSON.stringify(game)};`,
    `window.mapData = ${JSON.stringify(mapData)};`,
    "window.user = null;",
    "</script></head><body></body></html>",
  ].join("\n");
}

const GROUPS = [
  { id: 1, title: "Loot" },
  { id: 2, title: "Places" },
];

function page(categories: MapCategory[]): MapPage {
  return { gameTitle: "Example Quest", mapId: 11, categories };
}

function category(id: number, title: string, count: number, extra: Partial<MapCategory> = {}) {
  return { id, group: "Loot", title, premium: false, count, ...extra };
}

function markers(locations: [number, number][], withheld: [number, number][] = []): MapMarkers {
  return { locations: new Map(locations), withheld: new Map(withheld) };
}

function user(found: number[] = [], tracked: number[] = []): UserData {
  return { found: new Set(found), tracked: new Set(tracked), presets: [] };
}

const preset = (title: string, categories: number[], demo = false) => ({ title, categories, demo });

describe("CHALLENGE", () => {
  it("matches a bot-check page and not an ordinary one", () => {
    expect(CHALLENGE.test("<title>Just a moment...</title>")).toBe(true);
    expect(CHALLENGE.test("<title>Example Quest map</title>")).toBe(false);
  });

  it("matches a Fastly client challenge, by its title or its asset path", () => {
    expect(CHALLENGE.test("<title>Client Challenge</title>")).toBe(true);
    expect(CHALLENGE.test('<script src="/_fs-ch-AbC123/script.js"></script>')).toBe(true);
    expect(CHALLENGE.test('<a href="/example-quest/challenges">Challenges</a>')).toBe(false);
  });
});

describe("parseSitemap", () => {
  it("lists each game's maps in sitemap order, without duplicates", () => {
    const xml = [
      "<urlset>",
      loc("example-quest"),
      loc("example-quest/maps/world"),
      loc("example-quest/maps/caverns/"),
      loc("example-quest/maps/world"),
      loc("other-saga/maps/isle"),
      loc("example-quest/maps/world/extra"),
      "</urlset>",
    ].join("\n");
    const games = parseSitemap(xml);
    expect([...games.keys()]).toEqual(["example-quest", "other-saga"]);
    expect(games.get("example-quest")).toEqual(["world", "caverns"]);
    expect(games.get("other-saga")).toEqual(["isle"]);
  });

  it("gives a game without maps an empty list", () => {
    const games = parseSitemap(
      `<urlset>${loc("mapless-game")}${loc("example-quest/maps/world")}</urlset>`,
    );
    expect(games.get("mapless-game")).toEqual([]);
  });

  it("throws a shape error when no entry has a map", () => {
    expect(() => parseSitemap("<urlset></urlset>")).toThrow(MapGenieShapeError);
    expect(() => parseSitemap(`<urlset>${loc("mapless-game")}</urlset>`)).toThrow(
      MapGenieShapeError,
    );
  });
});

describe("parseMapPage", () => {
  it("reads categories given as an object keyed by id", () => {
    const html = mapPageHtml({
      map: { id: 11, slug: "world" },
      groups: GROUPS,
      categories: {
        "1": { id: 1, group_id: 1, title: "Chests", locations_count: 4 },
        "2": { id: 2, group_id: 2, title: "Towers", locations_count: 3, premium: true },
        "3": { id: 3, group_id: 9, title: "Caves" },
      },
    });
    expect(parseMapPage(html)).toEqual({
      gameTitle: "Example Quest",
      mapId: 11,
      categories: [
        { id: 1, group: "Loot", title: "Chests", premium: false, count: 4 },
        { id: 2, group: "Places", title: "Towers", premium: true, count: 3 },
        { id: 3, group: "(no group)", title: "Caves", premium: false, count: 0 },
      ],
    });
  });

  it("reads categories given as a list, skipping ones without a title or integer id", () => {
    const html = mapPageHtml({
      map: { id: 11 },
      groups: GROUPS,
      categories: [
        { id: 1, group_id: 1, title: "Chests", locations_count: 4 },
        { id: "x", group_id: 1, title: "Keys", locations_count: 2 },
        { id: 5, group_id: 1, locations_count: 2 },
        "junk",
      ],
    });
    expect(parseMapPage(html).categories).toEqual([
      { id: 1, group: "Loot", title: "Chests", premium: false, count: 4 },
    ]);
  });

  it("takes the game title from window.game.title", () => {
    const html = mapPageHtml({ map: { id: 11 }, categories: [] }, { title: "Other Saga" });
    expect(parseMapPage(html).gameTitle).toBe("Other Saga");
  });

  it("does not end the scan early at a }; or an escaped quote inside a string", () => {
    const html = mapPageHtml({
      map: { id: 11, note: 'ends "here"}; or ] not \\' },
      groups: GROUPS,
      categories: [{ id: 1, group_id: 1, title: 'The "Odd"}; One', locations_count: 2 }],
    });
    expect(html).toContain('\\"Odd\\"};');
    expect(parseMapPage(html).categories).toEqual([
      { id: 1, group: "Loot", title: 'The "Odd"}; One', premium: false, count: 2 },
    ]);
  });

  it("throws a shape error when window.mapData is missing", () => {
    const html = '<script>window.game = {"title":"Example Quest"};</script>';
    expect(() => parseMapPage(html)).toThrow(MapGenieShapeError);
    expect(() => parseMapPage(html)).toThrow("window.mapData not found");
  });

  it("throws a shape error when window.game.title is missing", () => {
    const data = { map: { id: 11 }, categories: [] };
    expect(() => parseMapPage(mapPageHtml(data, { id: 7 }))).toThrow(MapGenieShapeError);
    expect(() => parseMapPage(mapPageHtml(data, { id: 7 }))).toThrow("window.game has no title");
  });

  it("throws a shape error when map.id is not an integer", () => {
    for (const id of ["11", 1.5, null]) {
      const html = mapPageHtml({ map: { id }, categories: [] });
      expect(() => parseMapPage(html)).toThrow(MapGenieShapeError);
    }
  });

  it.each(["title", "locations_count", "group_id"])(
    "throws a shape error when no category has %s",
    (key) => {
      const full: Record<string, unknown> = {
        id: 1,
        group_id: 1,
        title: "Chests",
        locations_count: 4,
      };
      const rest = Object.fromEntries(Object.entries(full).filter(([k]) => k !== key));
      const html = mapPageHtml({ map: { id: 11 }, groups: GROUPS, categories: [rest, "junk"] });
      expect(() => parseMapPage(html)).toThrow(MapGenieShapeError);
      expect(() => parseMapPage(html)).toThrow(`no category in window.mapData has ${key}`);
    },
  );

  it("throws a shape error when no category's group_id matches a group", () => {
    const html = mapPageHtml({
      map: { id: 11 },
      groups: GROUPS,
      categories: [{ id: 1, group_id: 9, title: "Chests", locations_count: 4 }],
    });
    expect(() => parseMapPage(html)).toThrow(MapGenieShapeError);
    expect(() => parseMapPage(html)).toThrow(
      "no category's group_id matches window.mapData.groups",
    );
  });

  it("accepts a page with no categories, and categories without groups", () => {
    expect(
      parseMapPage(mapPageHtml({ map: { id: 11 }, groups: GROUPS, categories: [] })).categories,
    ).toEqual([]);
    const html = mapPageHtml({
      map: { id: 11 },
      categories: [{ id: 1, group_id: 9, title: "Chests", locations_count: 4 }],
    });
    expect(parseMapPage(html).categories).toEqual([
      { id: 1, group: "(no group)", title: "Chests", premium: false, count: 4 },
    ]);
  });

  it("keeps page text out of the error for an undecodable value", () => {
    const html =
      'window.game = {"title":"Example Quest"}; window.mapData = {"map": {"id": secret-text';
    expect(() => parseMapPage(html)).toThrow(MapGenieShapeError);
    try {
      parseMapPage(html);
    } catch (e) {
      expect((e as Error).message).toBe("window.mapData is not decodable JSON");
    }
  });
});

describe("parseMapData", () => {
  it("reads locations and the withheld counts from proCategoryLocationCounts", () => {
    const text = JSON.stringify({
      locations: [
        { id: 100, category_id: 1, title: "A chest" },
        { id: 101, category_id: 2 },
      ],
      proCategoryLocationCounts: { "3": 12 },
    });
    const data = parseMapData(text);
    expect([...data.locations]).toEqual([
      [100, 1],
      [101, 2],
    ]);
    expect([...data.withheld]).toEqual([[3, 12]]);
    expect(parseMapData('{"locations": []}').withheld.size).toBe(0);
  });

  it.each([
    ["an empty list, as PHP sends an empty map", []],
    ["an empty object", {}],
    ["null", null],
    ["false", false],
    ["0", 0],
    ["an empty string", ""],
  ])("takes proCategoryLocationCounts that is %s as nothing withheld", (_name, value) => {
    const text = JSON.stringify({
      locations: [{ id: 100, category_id: 1 }],
      proCategoryLocationCounts: value,
    });
    const data = parseMapData(text);
    expect(data.withheld.size).toBe(0);
    expect([...data.locations]).toEqual([[100, 1]]);
  });

  it("takes withheld counts that are digit strings as well as integers", () => {
    const text = JSON.stringify({
      locations: [],
      proCategoryLocationCounts: { "3": "12", "4": 5, "6": "0" },
    });
    expect([...parseMapData(text).withheld]).toEqual([
      [3, 12],
      [4, 5],
      [6, 0],
    ]);
  });

  it.each([
    ["a count that is not digits", { "3": "12a" }],
    ["a negative count string", { "3": "-1" }],
    ["a fractional count", { "3": 1.5 }],
    ["an empty count string", { "3": "" }],
    ["a count that is a list", { "3": [12] }],
    ["a key that is not a category id", { chests: 12 }],
    ["a list that is not empty", [12]],
    ["a number", 7],
    ["a string", "12"],
  ])("throws a shape error for proCategoryLocationCounts with %s", (_name, value) => {
    const text = JSON.stringify({ locations: [], proCategoryLocationCounts: value });
    expect(() => parseMapData(text)).toThrow(MapGenieShapeError);
  });

  it("throws a shape error for a location without an integer category_id", () => {
    const text = JSON.stringify({ locations: [{ id: 100, category_id: "1" }] });
    expect(() => parseMapData(text)).toThrow(MapGenieShapeError);
    expect(() => parseMapData("<html>not json</html>")).toThrow(MapGenieShapeError);
    expect(() => parseMapData('{"locations": {}}')).toThrow(MapGenieShapeError);
  });
});

describe("parseUserData", () => {
  it("keeps only the truthy entries of a locations object", () => {
    expect(parseUserData({ locations: { "5": true, "6": false } }).found).toEqual(new Set([5]));
  });

  it("reads an empty locations list as no finds", () => {
    expect(parseUserData({ locations: [] }).found).toEqual(new Set());
  });

  it("throws a shape error without locations", () => {
    expect(() => parseUserData({})).toThrow(MapGenieShapeError);
    expect(() => parseUserData(null)).toThrow(MapGenieShapeError);
    expect(() => parseUserData({ locations: "5" })).toThrow(MapGenieShapeError);
  });

  it("reads trackedCategoryIds, and treats absent or malformed as empty", () => {
    expect(parseUserData({ locations: [], trackedCategoryIds: [3, 4] }).tracked).toEqual(
      new Set([3, 4]),
    );
    expect(parseUserData({ locations: [] }).tracked).toEqual(new Set());
    expect(parseUserData({ locations: [], trackedCategoryIds: [3, "4"] }).tracked).toEqual(
      new Set(),
    );
  });

  it("skips a malformed preset and keeps the rest", () => {
    const data = {
      locations: [],
      presets: [
        { id: 1, title: "Mythic", categories: [3, 4] },
        { id: 2, title: "Broken", categories: [3, "x"] },
        { id: 3, categories: [3] },
        "junk",
        { id: 4, title: "Sample", categories: [], is_demo_preset: true },
      ],
    };
    expect(parseUserData(data).presets).toEqual([
      { title: "Mythic", categories: [3, 4], demo: false },
      { title: "Sample", categories: [], demo: true },
    ]);
    expect(parseUserData({ locations: [] }).presets).toEqual([]);
  });
});

describe("choosePreset", () => {
  it("compares versions numerically", () => {
    const chosen = choosePreset([preset("Mythic (v2)", [1]), preset("Mythic (v10)", [2])]);
    expect(chosen).toEqual(new Set([2]));
    expect(choosePreset([preset("Mythic (v1.10)", [1]), preset("Mythic (v1.9)", [2])])).toEqual(
      new Set([1]),
    );
  });

  it("prefers the higher version across the two names", () => {
    const chosen = choosePreset([preset("Mythic (v2)", [1]), preset("achievements (V3)", [2])]);
    expect(chosen).toEqual(new Set([2]));
  });

  it("gives a tie to Mythic", () => {
    expect(choosePreset([preset("Achievements", [1]), preset("Mythic", [2])])).toEqual(
      new Set([2]),
    );
    expect(choosePreset([preset("Achievements (v0)", [1]), preset("MYTHIC", [2])])).toEqual(
      new Set([2]),
    );
  });

  it("ignores a demo preset", () => {
    expect(choosePreset([preset("Mythic", [1], true)])).toBeNull();
    expect(choosePreset([preset("Mythic (v9)", [1], true), preset("Achievements", [2])])).toEqual(
      new Set([2]),
    );
  });

  it("does not take a title that merely starts with a candidate name", () => {
    expect(choosePreset([preset("Mythic run", [1])])).toBeNull();
  });

  it("returns null without a candidate", () => {
    expect(choosePreset([])).toBeNull();
    expect(choosePreset([preset("Everything", [1])])).toBeNull();
  });
});

describe("loginToken", () => {
  it("reads the _token input whatever the attribute order", () => {
    const html =
      '<meta name="csrf-token" content="m1"><form><input value="t1" type="hidden" name="_token"></form>';
    expect(loginToken(html)).toBe("t1");
  });

  it("falls back to the csrf-token meta tag", () => {
    const html =
      '<meta content="m1" name="csrf-token"><form><input type="email" name="email" value="x"></form>';
    expect(loginToken(html)).toBe("m1");
    expect(loginToken("<html><body>nothing here</body></html>")).toBeNull();
  });
});

describe("countMap", () => {
  it("counts found and total for two categories", () => {
    const progress = countMap(
      "world",
      page([category(1, "Chests", 3), category(2, "Keys", 1)]),
      markers([
        [100, 1],
        [101, 1],
        [102, 1],
        [103, 2],
        [104, 9],
      ]),
      user([100, 102, 104, 999]),
      null,
    );
    expect(progress).toEqual({
      map: "world",
      filters: [
        { group: "Loot", filter: "Chests", found: 2, total: 3, tracked: false, inPreset: false },
        { group: "Loot", filter: "Keys", found: 0, total: 1, tracked: false, inPreset: false },
      ],
      withheld: [],
      mismatches: 0,
    });
  });

  it("withholds a premium category whose markers are missing from the map data", () => {
    const progress = countMap(
      "world",
      page([category(1, "Chests", 1), category(2, "Relics", 12, { premium: true })]),
      markers([[100, 1]]),
      user(),
      null,
    );
    expect(progress.withheld).toEqual([{ group: "Loot", filter: "Relics", count: 12 }]);
    expect(progress.filters.map((f) => f.filter)).toEqual(["Chests"]);
    expect(progress.mismatches).toBe(0);
  });

  it("withholds a category listed in proCategoryLocationCounts", () => {
    const progress = countMap(
      "world",
      page([category(1, "Chests", 1), category(2, "Relics", 5)]),
      markers([[100, 1]], [[2, 7]]),
      user(),
      null,
    );
    expect(progress.withheld).toEqual([{ group: "Loot", filter: "Relics", count: 7 }]);
    expect(progress.filters.map((f) => f.filter)).toEqual(["Chests"]);
    expect(progress.mismatches).toBe(0);
  });

  it("counts a total that differs from the page count as a mismatch", () => {
    const progress = countMap(
      "world",
      page([category(1, "Chests", 5), category(2, "Keys", 1)]),
      markers([
        [100, 1],
        [103, 2],
      ]),
      user(),
      null,
    );
    expect(progress.mismatches).toBe(1);
    expect(progress.filters[0]).toMatchObject({ filter: "Chests", total: 1 });
  });

  it("flags tracked and in-preset categories", () => {
    const progress = countMap(
      "world",
      page([category(1, "Chests", 1), category(2, "Keys", 1)]),
      markers([
        [100, 1],
        [103, 2],
      ]),
      user([], [2]),
      new Set([1]),
    );
    expect(progress.filters).toEqual([
      { group: "Loot", filter: "Chests", found: 0, total: 1, tracked: false, inPreset: true },
      { group: "Loot", filter: "Keys", found: 0, total: 1, tracked: true, inPreset: false },
    ]);
  });

  it("sums categories that share a group and title", () => {
    const progress = countMap(
      "world",
      page([
        category(1, "Chests", 2),
        category(2, "Chests", 1),
        category(3, "Chests", 4, { group: "Bonus" }),
        category(4, "Relics", 3, { premium: true }),
        category(5, "Relics", 2, { premium: true }),
      ]),
      markers([
        [100, 1],
        [101, 1],
        [102, 2],
        [103, 3],
        [104, 3],
        [105, 3],
        [106, 3],
      ]),
      user([100, 102, 103], [2]),
      new Set([3]),
    );
    expect(progress.filters).toEqual([
      { group: "Bonus", filter: "Chests", found: 1, total: 4, tracked: false, inPreset: true },
      { group: "Loot", filter: "Chests", found: 2, total: 3, tracked: true, inPreset: false },
    ]);
    expect(progress.withheld).toEqual([{ group: "Loot", filter: "Relics", count: 5 }]);
  });
});
