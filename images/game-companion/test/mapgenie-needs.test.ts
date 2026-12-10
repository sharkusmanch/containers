import { describe, expect, it } from "vitest";
import {
  parseNeedsTable,
  plainCount,
  resolveFilters,
  resolveNeeds,
  setCount,
  type NeedRow,
} from "../src/server/mapgenie-needs.js";
import type { FilterCount, MapProgress } from "../src/server/mapgenie-parse.js";

// Everything here is invented: the games, the guides, their filters and the achievements.

const HEADER = "| Achievement | Needs | Map Genie filter | On the map |";
const RULE = "|-------------|-------|------------------|------------|";

/** A Collectibles page with the given table rows under the heading. */
const page = (rows: string[], before = "## Tracked on Map Genie\n\nMap: somewhere\n"): string =>
  [before, "## Filters for Achievements", "", HEADER, RULE, ...rows, "", "**Show only:** x"].join(
    "\n",
  );

const row = (over: Partial<NeedRow> = {}): NeedRow => ({
  achievement: "Treasure Hunter",
  scope: "achievement",
  needs: "40 of the 50 chests",
  count: 40,
  filterCell: "Chest",
  ...over,
});

describe("plainCount", () => {
  it.each([
    ["Stunt Master", "180 of the 240 stunts", 180],
    ["Sightseer", "75 of the 81 scenic spots", 75],
    ["Vault Breaker", "4 of the 6 vaults", 4],
    ["Hoop Dreams", "60 of 70", 60],
    ["Hoarder", "1,250 of 2,000 coins", 1250],
    ["Shrine Seeker", "40 shrines", 40],
    ["Lone Number", "12", 12],
    ["Bold", "  33 of 33  ", 33],
    ["Partial", "10 of all 14 lanterns", 10],
    ["Shard Seeker", "45 shards (70 for the vault)", 45],
    ["Altar Keeper", "36 points spent; 9 of the 40 come from altars", 36],
    ["Dragon Slayer", "4 dragons: Ash, Ember, Cinder and Soot", 4],
    ["Crew Buster", "6 hideouts of crew Q5", 6],
  ])("%s: %s is a plain count of %i", (achievement, needs, count) => {
    expect(plainCount(achievement, needs)).toBe(count);
  });

  it.each([
    ["Deck Builder", "2 complete card sets"],
    ["Turf War", "One raid on each of the 7 crews"],
    ["Turf Wars", "7 crews, one raid on each"],
    ["Road Warrior", "12 different race wins"],
    ["Card Sets Found", "8 of the 10 sets"],
    ["Relic Sets Completed", "4 of 6 (do all 6)"],
    ["Window Shopper", "30 of 64 (any 30 different shops)"],
    ["Menagerie", "6 kinds of bird"],
    ["Milliner", "10 types of hat"],
    ["Rare Finds", "1 of every rarity"],
    ["Beast Tamer", "3, one of the six rare beasts"],
    ["Full Set", "12 of 12"],
    ["Explorer", "All 40 shrines"],
    ["Flyer", "Gold on a trial at all 9 towers"],
    ["Mapper", "100% of the map"],
    ["Podium", "3rd place in every cup"],
    ["Bad Count", "1,25 coins"],
    ["Decimal", "1.5 hours"],
    ["Slash", "12/20 relics"],
    ["Zero", "0 of 5"],
    ["Hoarder Supreme", "150 coins, 90 gems, 12 keys"],
    ["Upgrader", "48 upgrades, 11 of them rare"],
    ["Admiral", "6 ships in 3 fights"],
    ["Empty", ""],
  ])("%s: %s is not a plain count", (achievement, needs) => {
    expect(plainCount(achievement, needs)).toBeNull();
  });
});

describe("setCount", () => {
  it.each([
    ["Deck Builder", "2 complete card sets", 2],
    ["Card Sets Found", "15 of the 18 sets (skipping Jokers, Kings and Queens)", 15],
    ["Relic Sets Completed", "4 of 6 (do all 6)", 4],
  ])("%s: %s asks for %i sets", (achievement, needs, count) => {
    expect(setCount(achievement, needs)).toBe(count);
  });

  it.each([
    ["Treasure Hunter", "40 of the 50 chests"],
    ["Road Warrior", "12 different race wins"],
    ["Turf War", "One raid on each of the 7 crews"],
    ["Card Collector", "All 18 sets"],
    ["Sets of Zero", "0 of 5"],
    ["Empty Set", ""],
    ["Fashionista", "1 complete outfit set"],
    ["Set Sail", "5 of the 6 islands"],
    ["Full Set", "12 of 12"],
  ])("%s: %s is no sets count", (achievement, needs) => {
    expect(setCount(achievement, needs)).toBeNull();
  });
});

describe("parseNeedsTable", () => {
  it("reads every row the map can count", () => {
    const text = page([
      "| Treasure Hunter | 40 of the 50 chests | Chest | 50 ✓ |",
      "| Deck Builder | 2 complete card sets | Red Deck, Blue Deck | 48 (24 each) ✓ |",
      "| Pilgrim | Every shrine with each hero | Shrine (to find them) | n/a: the map marks a shrine once, not per hero |",
      "| Cartographer | Every region charted | None | n/a: no filter |",
      "| 100%: Chests Opened | 45 of 50 | Chest | 50 ✓ |",
      "| 100%:Relic Sets Completed | 4 of 6 (do all 6) | Relic | 6 ✓ |",
    ]);
    expect(parseNeedsTable(["# Overview\n\nNothing here.", text])).toEqual({
      ok: true,
      rows: [
        row(),
        row({
          achievement: "Deck Builder",
          needs: "2 complete card sets",
          count: null,
          filterCell: "Red Deck, Blue Deck",
        }),
        row({ achievement: "Chests Opened", scope: "100%", needs: "45 of 50", count: 45 }),
        row({
          achievement: "Relic Sets Completed",
          scope: "100%",
          needs: "4 of 6 (do all 6)",
          count: null,
          filterCell: "Relic",
        }),
      ],
    });
  });

  it("reads the cells as plain text", () => {
    const text = page([
      "| **Golden Touch** | **12** of the [20 idols](https://example.com/idols) | `Idol` \\| Altar | 20 ✓ |",
      "|  Spaced   Out  |  7  shards | Shard\\_Blue | 9 |",
      "| Line<br>Break | 4 of 4 | Gem | 4 |",
    ]);
    expect(parseNeedsTable([text])).toEqual({
      ok: true,
      rows: [
        row({
          achievement: "Golden Touch",
          needs: "12 of the 20 idols",
          count: 12,
          filterCell: "Idol | Altar",
        }),
        row({ achievement: "Spaced Out", needs: "7 shards", count: 7, filterCell: "Shard_Blue" }),
        row({ achievement: "Line Break", needs: "4 of 4", count: 4, filterCell: "Gem" }),
      ],
    });
  });

  it("cuts a long Needs to 120 characters, after the plain-count rule has read all of it", () => {
    const long = `30 of 64 ${"x".repeat(150)} (any 30 different shops)`;
    const result = parseNeedsTable([page([`| Window Shopper | ${long} | Store | 91 |`])]);
    expect(result.ok).toBe(true);
    const [first] = result.ok ? result.rows : [];
    expect(first?.count).toBeNull();
    expect(first?.needs).toHaveLength(120);
    expect(first?.needs.endsWith("…")).toBe(true);
    expect(first?.needs.startsWith("30 of 64 xxx")).toBe(true);
  });

  it("keeps the first of two rows for the same achievement and scope", () => {
    const text = page([
      "| Treasure Hunter | 40 of the 50 chests | Chest | 50 |",
      "| Treasure Hunter | 10 of 10 | Big Chest | 10 |",
      "| 100%: Treasure Hunter | 50 of 50 | Chest | 50 |",
    ]);
    const result = parseNeedsTable([text]);
    expect(result.ok && result.rows.map((r) => [r.scope, r.needs])).toEqual([
      ["achievement", "40 of the 50 chests"],
      ["100%", "50 of 50"],
    ]);
  });

  it("finds the columns by name, extra columns and a Verdict included", () => {
    const text = [
      "## Filters for Achievements",
      "| On the map | Achievement | Map Genie filter(s) | Needs | Verdict |",
      "|:--|:--:|--:|---|---|",
      "| 50 | Treasure Hunter | Chest | 40 of the 50 chests | ✓ |",
      "| 18 | Speed Demon | Race Start (to find the starts) | 6 race medals | n/a: medals are not markers |",
      "| — | Lost Pages | none | 16 pages | N/A, no filter |",
    ].join("\n");
    expect(parseNeedsTable([text])).toEqual({ ok: true, rows: [row()] });
  });

  it("reads Windows line endings", () => {
    const text = page(["| Treasure Hunter | 40 of the 50 chests | Chest | 50 |"]).replace(
      /\n/g,
      "\r\n",
    );
    expect(parseNeedsTable([text])).toEqual({ ok: true, rows: [row()] });
  });

  it("reads the table only up to its last row, and only in its own section", () => {
    const text = [
      "## Filters for Achievements",
      "",
      "Turn these on first.",
      "",
      HEADER,
      RULE,
      "| Treasure Hunter | 40 of the 50 chests | Chest | 50 |",
      "Not a row: the table ended.",
      "| Stray | 9 of 9 | Gem | 9 |",
      "## Missable Collectibles",
      HEADER,
      RULE,
      "| Lost Idol | 1 idol | Idol | 1 |",
    ].join("\n");
    expect(parseNeedsTable([text])).toEqual({ ok: true, rows: [row()] });
  });

  it("skips a row with too few cells or no achievement", () => {
    const text = page([
      "| Short | 3 of 3 |",
      "|  | 5 of 5 | Gem | 5 |",
      "| 100%: | 5 of 5 | Gem | 5 |",
      "| Treasure Hunter | 40 of the 50 chests | Chest | 50 |",
    ]);
    expect(parseNeedsTable([text])).toEqual({ ok: true, rows: [row()] });
  });

  it("reads a table without rows as no rows", () => {
    expect(parseNeedsTable([page([])])).toEqual({ ok: true, rows: [] });
  });

  it("uses the first page with the heading, in the pages' order", () => {
    const first = page(["| Treasure Hunter | 40 of the 50 chests | Chest | 50 |"]);
    const second = page(["| Other | 9 of 9 | Gem | 9 |"]);
    expect(parseNeedsTable(["# Intro", first, second])).toEqual({ ok: true, rows: [row()] });
  });

  it("accepts the heading at another level and in any case", () => {
    const text = page(["| Treasure Hunter | 40 of the 50 chests | Chest | 50 |"]).replace(
      "## Filters for Achievements",
      "### filters for achievements",
    );
    expect(parseNeedsTable([text])).toEqual({ ok: true, rows: [row()] });
  });

  it("says there is no page when no page has the heading", () => {
    expect(parseNeedsTable([])).toEqual({ ok: false, reason: "page" });
    expect(parseNeedsTable(["# Collectibles\n\n## Filters\n" + HEADER + "\n" + RULE])).toEqual({
      ok: false,
      reason: "page",
    });
  });

  it.each([
    ["no table", "## Filters for Achievements\n\nSee the map.\n\n## Next\n" + HEADER + "\n" + RULE],
    ["no separator row", `## Filters for Achievements\n${HEADER}\n| A | 1 of 1 | Gem | 1 |`],
    [
      "no Needs column",
      "## Filters for Achievements\n| Achievement | Map Genie filter | On the map |\n|---|---|---|\n| A | Gem | 1 |",
    ],
    [
      "no On the map column",
      "## Filters for Achievements\n| Achievement | Needs | Map Genie filter |\n|---|---|---|\n| A | 1 of 1 | Gem |",
    ],
    [
      "no Map Genie filter column",
      "## Filters for Achievements\n| Achievement | Needs | Filter | On the map |\n|---|---|---|---|\n| A | 1 | Gem | 1 |",
    ],
  ])("says the table is unreadable with %s", (_name, text) => {
    expect(parseNeedsTable([text])).toEqual({ ok: false, reason: "table" });
  });
});

describe("resolveFilters", () => {
  const known = [
    { group: "Loot", filter: "Chest" },
    { group: "Loot", filter: "Big Chest" },
    { group: "Loot", filter: "Chest Key" },
    { group: "Crews", filter: "Red Hands" },
    { group: "Crews", filter: "Blue Hats" },
    { group: "Crews", filter: "Crew$" },
    { group: "Racing", filter: "Hit 'n' Dash" },
    { group: "Racing", filter: "Race Start" },
    { group: "Services", filter: "Kiosk" },
    { group: "Services", filter: "Kiosk (Mobile)" },
    { group: "Trading Cards", filter: "Red Deck" },
    { group: "Trading Cards", filter: "Blue Deck" },
    { group: "Trading Cards", filter: "Green Deck" },
    { group: "Extras", filter: "Shrine" },
    { group: "Extras", filter: "Page Trade" },
  ];
  const names = (cell: string): string[] => resolveFilters(cell, known).map((f) => f.filter);

  it("matches exact filter names as whole phrases", () => {
    // Sorted by group, then filter: Extras before Loot.
    expect(names("Chest, Shrine")).toEqual(["Shrine", "Chest"]);
    expect(names("Chests and a Chestnut")).toEqual([]);
    expect(names("the chest by the shrine")).toEqual([]);
    expect(names("Shrine (to find them)")).toEqual(["Shrine"]);
  });

  it("matches the longest name first and masks it, so a shorter name inside it is not matched", () => {
    expect(names("Big Chest")).toEqual(["Big Chest"]);
    expect(names("Big Chest, Chest Key")).toEqual(["Big Chest", "Chest Key"]);
    expect(names("Big Chest, Chest")).toEqual(["Big Chest", "Chest"]);
    expect(names("Kiosk (Mobile)")).toEqual(["Kiosk (Mobile)"]);
    expect(names("Kiosk, Kiosk (Mobile)")).toEqual(["Kiosk", "Kiosk (Mobile)"]);
  });

  it("matches names with punctuation, and curly quotes as straight ones", () => {
    expect(names("Crew$, Hit ’n’ Dash")).toEqual(["Crew$", "Hit 'n' Dash"]);
    expect(names("Red  Hands and Blue Hats")).toEqual(["Blue Hats", "Red Hands"]);
  });

  it("takes every filter of a group named with the word filters", () => {
    expect(names("the three Trading Cards filters")).toEqual([
      "Blue Deck",
      "Green Deck",
      "Red Deck",
    ]);
    expect(names("The 3 card filters under Trading Cards")).toEqual([
      "Blue Deck",
      "Green Deck",
      "Red Deck",
    ]);
    expect(names("All the Crews filters, plus Chest")).toEqual([
      "Blue Hats",
      "Crew$",
      "Red Hands",
      "Chest",
    ]);
  });

  it("ignores a group named without the word filters, and other prose", () => {
    expect(names("Page Trade; the rest are ticked in the guide under Trading Cards")).toEqual([
      "Page Trade",
    ]);
    expect(names("the cheapest three, then more")).toEqual([]);
  });

  it("resolves None, n/a and an empty cell to nothing", () => {
    expect(names("None")).toEqual([]);
    expect(names("none (no filter fits)")).toEqual([]);
    expect(names("n/a")).toEqual([]);
    expect(names("—")).toEqual([]);
    expect(names("")).toEqual([]);
  });

  it("returns a name found in two groups under both, sorted by group and filter", () => {
    const twice = [...known, { group: "Bonus", filter: "Shrine" }];
    expect(resolveFilters("Shrine, Chest", twice)).toEqual([
      { group: "Bonus", filter: "Shrine" },
      { group: "Extras", filter: "Shrine" },
      { group: "Loot", filter: "Chest" },
    ]);
  });

  it("resolves nothing when no filter is known", () => {
    expect(resolveFilters("Chest", [])).toEqual([]);
  });
});

describe("resolveNeeds", () => {
  const f = (group: string, filter: string, total: number, found = 0): FilterCount => ({
    group,
    filter,
    found,
    total,
    tracked: false,
    inPreset: false,
  });
  const maps: MapProgress[] = [
    {
      map: "south",
      filters: [f("Loot", "Chest", 30), f("Loot", "Big Chest", 5), f("Extras", "Page Trade", 7)],
      withheld: [{ group: "Loot", filter: "Relic", count: 4 }],
      mismatches: 0,
    },
    {
      map: "north",
      filters: [f("Loot", "Chest", 20)],
      withheld: [],
      mismatches: 0,
    },
  ];

  it("counts a row's filters on every map that has them", () => {
    expect(resolveNeeds([row({ filterCell: "Chest, Big Chest" })], maps, false)).toEqual([
      {
        achievement: "Treasure Hunter",
        scope: "achievement",
        needs: "40 of the 50 chests",
        need: 40,
        filters: [
          { map: "north", group: "Loot", filter: "Chest" },
          { map: "south", group: "Loot", filter: "Big Chest" },
          { map: "south", group: "Loot", filter: "Chest" },
        ],
      },
    ]);
  });

  it("gives no number for a row that is not a plain count", () => {
    const [view] = resolveNeeds([row({ needs: "3 complete sets", count: null })], maps, false);
    expect(view?.need).toBeNull();
    expect(view?.filters).toHaveLength(2);
  });

  it("gives no number when the row's markers cannot hold the count", () => {
    const [view] = resolveNeeds(
      [row({ achievement: "Bookworm", needs: "25 of 28", count: 25, filterCell: "Page Trade" })],
      maps,
      false,
    );
    expect(view).toMatchObject({ need: null, filters: [{ map: "south", filter: "Page Trade" }] });
    const [exact] = resolveNeeds([row({ count: 7, filterCell: "Page Trade" })], maps, false);
    expect(exact?.need).toBe(7);
  });

  it("counts a withheld filter's markers", () => {
    const [view] = resolveNeeds([row({ count: 4, filterCell: "Relic" })], maps, false);
    expect(view).toMatchObject({
      need: 4,
      filters: [{ map: "south", group: "Loot", filter: "Relic" }],
    });
  });

  it("keeps a row with no filters, without a number, when the guide has one game", () => {
    expect(resolveNeeds([row({ filterCell: "None" })], maps, false)).toEqual([
      {
        achievement: "Treasure Hunter",
        scope: "achievement",
        needs: "40 of the 50 chests",
        need: null,
        filters: [],
      },
    ]);
  });

  it("drops a row none of whose filters is this game's when the guide has several games", () => {
    const rows = [row({ achievement: "Ours" }), row({ achievement: "Theirs", filterCell: "Gem" })];
    expect(resolveNeeds(rows, maps, true).map((v) => v.achievement)).toEqual(["Ours"]);
    expect(resolveNeeds(rows, maps, false).map((v) => v.achievement)).toEqual(["Ours", "Theirs"]);
  });

  it("resolves nothing before the game's first read", () => {
    expect(resolveNeeds([row()], [], false)).toEqual([
      {
        achievement: "Treasure Hunter",
        scope: "achievement",
        needs: "40 of the 50 chests",
        need: null,
        filters: [],
      },
    ]);
  });
});

describe("resolveNeeds for sets rows", () => {
  const card = (filter: string, total: number, inPreset: boolean): FilterCount => ({
    group: "Cards",
    filter,
    found: 0,
    total,
    tracked: false,
    inPreset,
  });
  const deck = (inPreset: (name: string) => boolean): MapProgress[] => [
    {
      map: "city",
      filters: [
        card("Jokers", 10, inPreset("Jokers")),
        card("Kings", 12, inPreset("Kings")),
        card("Queens", 8, inPreset("Queens")),
        card("Aces", 6, inPreset("Aces")),
      ],
      withheld: [],
      mismatches: 0,
    },
    { map: "coast", filters: [card("Kings", 4, inPreset("Kings"))], withheld: [], mismatches: 0 },
  ];
  const setsRow = (needs: string, filterCell: string): NeedRow =>
    row({ achievement: "Card Sets Found", scope: "100%", needs, count: null, filterCell });

  it("counts the markers of the preset's sets when they are the number asked for", () => {
    const maps = deck((n) => n !== "Aces");
    const [view] = resolveNeeds(
      [setsRow("3 of the 4 sets (skipping Aces)", "The card filters under Cards")],
      maps,
      false,
    );
    expect(view).toMatchObject({
      need: 34,
      filters: [
        { map: "city", group: "Cards", filter: "Jokers" },
        { map: "city", group: "Cards", filter: "Kings" },
        { map: "city", group: "Cards", filter: "Queens" },
        { map: "coast", group: "Cards", filter: "Kings" },
      ],
    });
  });

  it("counts the named sets when the game has no preset", () => {
    const [view] = resolveNeeds(
      [setsRow("2 complete card sets", "Kings, Aces")],
      deck(() => false),
      false,
    );
    expect(view).toMatchObject({ need: 22 });
    expect(view?.filters.map((f) => f.filter)).toEqual(["Aces", "Kings", "Kings"]);
  });

  it("gives no number, and keeps every named filter, when the kept sets are not the number asked for", () => {
    const maps = deck((n) => n !== "Aces");
    const [view] = resolveNeeds(
      [setsRow("2 of the 4 sets", "The card filters under Cards")],
      maps,
      false,
    );
    expect(view?.need).toBeNull();
    expect(view?.filters).toHaveLength(5);
  });

  it("leaves out a named set that is not in the preset, even when the cell names it", () => {
    const maps = deck((n) => n === "Kings" || n === "Queens");
    const [view] = resolveNeeds(
      [setsRow("3 complete card sets", "Kings, Queens, Aces")],
      maps,
      false,
    );
    expect(view?.need).toBeNull();
    const [two] = resolveNeeds(
      [setsRow("2 complete card sets", "Kings, Queens, Aces")],
      maps,
      false,
    );
    expect(two).toMatchObject({ need: 24 });
    expect(two?.filters.map((f) => f.filter)).toEqual(["Kings", "Queens", "Kings"]);
  });

  it("does not change a plain-count row, whatever the preset holds", () => {
    const maps = deck((n) => n === "Kings");
    const [view] = resolveNeeds(
      [row({ needs: "20 of the 36 cards", count: 20, filterCell: "Jokers, Kings, Queens, Aces" })],
      maps,
      false,
    );
    expect(view?.need).toBe(20);
    expect(view?.filters).toHaveLength(5);
  });
});
