import { describe, expect, it } from "vitest";
import type { RequestKind, RequestResult } from "../src/server/mapgenie-http.js";
import {
  renderMapGenieMetrics,
  type GameSnapshot,
  type MapGenieSnapshot,
} from "../src/server/mapgenie-metrics.js";

const P = "game_companion_mapgenie_";
const KINDS: RequestKind[] = ["page", "map_data", "user", "login"];
const RESULTS: RequestResult[] = ["ok", "error", "rejected"];

function requests(
  values: Partial<Record<`${RequestKind}/${RequestResult}`, number>> = {},
): MapGenieSnapshot["requests"] {
  return KINDS.flatMap((kind) =>
    RESULTS.map((result) => ({ kind, result, value: values[`${kind}/${result}`] ?? 0 })),
  );
}

function game(over: Partial<GameSnapshot> = {}): GameSnapshot {
  return {
    game: "example-quest",
    title: "Example Quest",
    guide: "Example Quest Guide",
    maps: [],
    lastReadAt: null,
    sessionActive: false,
    sessionFound: 0,
    needs: [],
    ...over,
  };
}

function snapshot(over: Partial<MapGenieSnapshot> = {}): MapGenieSnapshot {
  return {
    games: [],
    requests: requests(),
    signinBlocked: false,
    challengeBlocked: false,
    budgetExhausted: false,
    ...over,
  };
}

/** The sample lines: everything that is not a comment. */
const samples = (text: string): string[] =>
  text.split("\n").filter((line) => line !== "" && !line.startsWith("#"));

const FAMILIES = [
  "configured",
  "game_info",
  "found",
  "total",
  "tracked",
  "in_preset",
  "withheld",
  "need",
  "need_filter",
  "need_info",
  "last_read_timestamp_seconds",
  "session_active",
  "session_found",
  "requests_total",
  "signin_blocked",
  "challenge_blocked",
  "budget_exhausted",
  "canary_ok",
  "canary_challenged",
  "canary_last_check_timestamp_seconds",
];

describe("renderMapGenieMetrics", () => {
  it("renders a snapshot", () => {
    const text = renderMapGenieMetrics(
      snapshot({
        games: [
          game({
            maps: [
              {
                map: "old-town",
                filters: [
                  {
                    group: "Collectibles",
                    filter: "Trading Cards",
                    found: 3,
                    total: 40,
                    tracked: true,
                    inPreset: true,
                  },
                  {
                    group: "Locations",
                    filter: "Shops",
                    found: 0,
                    total: 12,
                    tracked: false,
                    inPreset: false,
                  },
                ],
                withheld: [{ group: "Collectibles", filter: "Hidden Relics", count: 25 }],
                mismatches: 0,
              },
            ],
            lastReadAt: 1_800_000_123_999,
            sessionActive: true,
            sessionFound: 2,
          }),
        ],
        requests: requests({ "page/ok": 4, "user/error": 1, "login/rejected": 2 }),
        budgetExhausted: true,
      }),
    );
    const a = `game="example-quest",map="old-town",group="Collectibles",filter="Trading Cards"`;
    const b = `game="example-quest",map="old-town",group="Locations",filter="Shops"`;
    const w = `game="example-quest",map="old-town",group="Collectibles",filter="Hidden Relics"`;
    expect(text).toBe(
      [
        `# HELP ${P}configured 1 when Map Genie progress is enabled.`,
        `# TYPE ${P}configured gauge`,
        `${P}configured 1`,
        `# HELP ${P}game_info Always 1; names a Map Genie game and the guide it belongs to.`,
        `# TYPE ${P}game_info gauge`,
        `${P}game_info{game="example-quest",title="Example Quest",guide="Example Quest Guide"} 1`,
        `# HELP ${P}found Locations marked found in a filter.`,
        `# TYPE ${P}found gauge`,
        `${P}found{${a}} 3`,
        `${P}found{${b}} 0`,
        `# HELP ${P}total Locations in a filter.`,
        `# TYPE ${P}total gauge`,
        `${P}total{${a}} 40`,
        `${P}total{${b}} 12`,
        `# HELP ${P}tracked 1 when the filter is a tracked category.`,
        `# TYPE ${P}tracked gauge`,
        `${P}tracked{${a}} 1`,
        `${P}tracked{${b}} 0`,
        `# HELP ${P}in_preset 1 when the filter is in the chosen preset.`,
        `# TYPE ${P}in_preset gauge`,
        `${P}in_preset{${a}} 1`,
        `${P}in_preset{${b}} 0`,
        `# HELP ${P}withheld Locations in a filter that the map does not publish.`,
        `# TYPE ${P}withheld gauge`,
        `${P}withheld{${w}} 25`,
        `# HELP ${P}need The count an achievement needs, for a guide row that is a plain count of its markers or a counted sets row.`,
        `# TYPE ${P}need gauge`,
        `# HELP ${P}need_filter Always 1; a filter on a map whose found locations count toward a guide row.`,
        `# TYPE ${P}need_filter gauge`,
        `# HELP ${P}need_info Always 1; a guide row the map can count, with its Needs text.`,
        `# TYPE ${P}need_info gauge`,
        `# HELP ${P}last_read_timestamp_seconds Unix time of the last successful read of a game.`,
        `# TYPE ${P}last_read_timestamp_seconds gauge`,
        `${P}last_read_timestamp_seconds{game="example-quest"} 1800000123`,
        `# HELP ${P}session_active 1 while the game is being played.`,
        `# TYPE ${P}session_active gauge`,
        `${P}session_active{game="example-quest"} 1`,
        `# HELP ${P}session_found Locations found since the current or latest session began.`,
        `# TYPE ${P}session_found gauge`,
        `${P}session_found{game="example-quest"} 2`,
        `# HELP ${P}requests_total Requests made to Map Genie, by kind and result.`,
        `# TYPE ${P}requests_total counter`,
        `${P}requests_total{kind="page",result="ok"} 4`,
        `${P}requests_total{kind="page",result="error"} 0`,
        `${P}requests_total{kind="page",result="rejected"} 0`,
        `${P}requests_total{kind="map_data",result="ok"} 0`,
        `${P}requests_total{kind="map_data",result="error"} 0`,
        `${P}requests_total{kind="map_data",result="rejected"} 0`,
        `${P}requests_total{kind="user",result="ok"} 0`,
        `${P}requests_total{kind="user",result="error"} 1`,
        `${P}requests_total{kind="user",result="rejected"} 0`,
        `${P}requests_total{kind="login",result="ok"} 0`,
        `${P}requests_total{kind="login",result="error"} 0`,
        `${P}requests_total{kind="login",result="rejected"} 2`,
        `# HELP ${P}signin_blocked 1 while Map Genie sign-in is blocked.`,
        `# TYPE ${P}signin_blocked gauge`,
        `${P}signin_blocked 0`,
        `# HELP ${P}challenge_blocked 1 while reads are stopped after a bot check.`,
        `# TYPE ${P}challenge_blocked gauge`,
        `${P}challenge_blocked 0`,
        `# HELP ${P}budget_exhausted 1 when the daily request budget is used up.`,
        `# TYPE ${P}budget_exhausted gauge`,
        `${P}budget_exhausted 1`,
        `# HELP ${P}canary_ok 1 when the last anonymous check got Map Genie's sign-in form.`,
        `# TYPE ${P}canary_ok gauge`,
        `# HELP ${P}canary_challenged 1 when the last anonymous check got a bot-check page.`,
        `# TYPE ${P}canary_challenged gauge`,
        `# HELP ${P}canary_last_check_timestamp_seconds Unix time of the last anonymous check of Map Genie.`,
        `# TYPE ${P}canary_last_check_timestamp_seconds gauge`,
        "",
      ].join("\n"),
    );
  });

  it("renders only configured 0 when not configured", () => {
    expect(renderMapGenieMetrics(null)).toBe(
      `# HELP ${P}configured 1 when Map Genie progress is enabled.\n` +
        `# TYPE ${P}configured gauge\n` +
        `${P}configured 0\n`,
    );
  });

  it("renders the canary's last result, and nothing for it before the first check", () => {
    const lines = (canary: MapGenieSnapshot["canary"]) =>
      samples(renderMapGenieMetrics(snapshot(canary === undefined ? {} : { canary }))).filter((l) =>
        l.includes("canary"),
      );
    expect(lines(undefined)).toStrictEqual([]);
    expect(lines({ result: null, checkedAt: null })).toStrictEqual([]);
    const at = Date.UTC(2026, 11, 8, 22, 0, 0) + 999;
    expect(lines({ result: "ok", checkedAt: at })).toStrictEqual([
      `${P}canary_ok 1`,
      `${P}canary_challenged 0`,
      `${P}canary_last_check_timestamp_seconds ${Math.floor(at / 1000)}`,
    ]);
    expect(lines({ result: "challenge", checkedAt: at }).slice(0, 2)).toStrictEqual([
      `${P}canary_ok 0`,
      `${P}canary_challenged 1`,
    ]);
    expect(lines({ result: "error", checkedAt: at }).slice(0, 2)).toStrictEqual([
      `${P}canary_ok 0`,
      `${P}canary_challenged 0`,
    ]);
  });

  it("keeps every family's HELP and TYPE lines when no game has data", () => {
    const text = renderMapGenieMetrics(snapshot());
    const lines = text.split("\n");
    for (const family of FAMILIES) {
      expect(lines.filter((l) => l.startsWith(`# HELP ${P}${family} `))).toHaveLength(1);
      expect(lines.filter((l) => l.startsWith(`# TYPE ${P}${family} `))).toHaveLength(1);
    }
    // Families appear in the fixed order.
    expect(lines.filter((l) => l.startsWith("# TYPE ")).map((l) => l.split(" ")[2])).toStrictEqual(
      FAMILIES.map((f) => P + f),
    );
    // Only the label-free gauges and the request counters have samples.
    expect(samples(text)).toHaveLength(4 + 12);
    expect(text.endsWith("\n")).toBe(true);
    expect(text).not.toContain("\n\n");
  });

  it("escapes label values", () => {
    const text = renderMapGenieMetrics(
      snapshot({
        games: [
          game({
            title: 'Quest "II"\\Redux\nline',
            guide: 'A "guide"',
            maps: [
              {
                map: "old-town",
                filters: [
                  {
                    group: "Back\\slash",
                    filter: 'Say "hi"\nthere\\n',
                    found: 1,
                    total: 2,
                    tracked: false,
                    inPreset: false,
                  },
                ],
                withheld: [{ group: 'G"', filter: "F\\", count: 1 }],
                mismatches: 0,
              },
            ],
          }),
        ],
      }),
    );
    expect(text).toContain(
      `${P}game_info{game="example-quest",title="Quest \\"II\\"\\\\Redux\\nline",guide="A \\"guide\\""} 1\n`,
    );
    expect(text).toContain(
      `${P}found{game="example-quest",map="old-town",group="Back\\\\slash",filter="Say \\"hi\\"\\nthere\\\\n"} 1\n`,
    );
    expect(text).toContain(
      `${P}withheld{game="example-quest",map="old-town",group="G\\"",filter="F\\\\"} 1\n`,
    );
    // No raw newline ever lands inside a sample line.
    for (const line of samples(text)) expect(line).toMatch(/^[a-z_]+(\{.*\})? -?\d+$/);
  });

  it("always lists all 12 request counters", () => {
    // Whatever order or gaps the snapshot carries, all 12 pairs come out once, in a fixed order.
    const text = renderMapGenieMetrics(
      snapshot({
        requests: [
          { kind: "login", result: "rejected", value: 7 },
          { kind: "page", result: "ok", value: 3 },
        ],
      }),
    );
    const lines = samples(text).filter((l) => l.startsWith(`${P}requests_total`));
    expect(lines).toStrictEqual(
      KINDS.flatMap((kind) =>
        RESULTS.map((result) => {
          const value = kind === "login" && result === "rejected" ? 7 : 0;
          const shown = kind === "page" && result === "ok" ? 3 : value;
          return `${P}requests_total{kind="${kind}",result="${result}"} ${shown}`;
        }),
      ),
    );
    expect(renderMapGenieMetrics(snapshot({ requests: [] }))).toContain(
      `${P}requests_total{kind="map_data",result="error"} 0\n`,
    );
  });

  it("omits last_read for a game never read", () => {
    const text = renderMapGenieMetrics(
      snapshot({
        games: [
          game({ game: "never-read", lastReadAt: null }),
          game({ game: "read-once", lastReadAt: 1_700_000_000_000 }),
        ],
      }),
    );
    const lines = samples(text).filter((l) => l.startsWith(`${P}last_read_timestamp_seconds`));
    expect(lines).toStrictEqual([`${P}last_read_timestamp_seconds{game="read-once"} 1700000000`]);
    // The other per-game families still cover both.
    expect(text).toContain(`${P}session_active{game="never-read"} 0\n`);
    expect(text).toContain(`${P}session_found{game="never-read"} 0\n`);
  });

  it("sorts samples by game, map, group and filter", () => {
    const f = (
      group: string,
      filter: string,
    ): MapGenieSnapshot["games"][0]["maps"][0]["filters"][0] => ({
      group,
      filter,
      found: 0,
      total: 1,
      tracked: false,
      inPreset: false,
    });
    const text = renderMapGenieMetrics(
      snapshot({
        games: [
          game({
            game: "zeta-saga",
            maps: [{ map: "world", filters: [f("A", "A")], withheld: [], mismatches: 0 }],
          }),
          game({
            game: "alpha-tale",
            maps: [
              {
                map: "south",
                filters: [f("B", "A"), f("A", "Z"), f("A", "B")],
                withheld: [
                  { group: "Z", filter: "A", count: 1 },
                  { group: "A", filter: "A", count: 2 },
                ],
                mismatches: 0,
              },
              { map: "north", filters: [f("Z", "Z")], withheld: [], mismatches: 0 },
            ],
          }),
        ],
      }),
    );
    const labels = (family: string): string[] =>
      samples(text)
        .filter((l) => l.startsWith(`${P}${family}{`))
        .map((l) => l.slice(l.indexOf("{")));
    const expected = [
      `{game="alpha-tale",map="north",group="Z",filter="Z"} `,
      `{game="alpha-tale",map="south",group="A",filter="B"} `,
      `{game="alpha-tale",map="south",group="A",filter="Z"} `,
      `{game="alpha-tale",map="south",group="B",filter="A"} `,
      `{game="zeta-saga",map="world",group="A",filter="A"} `,
    ];
    expect(labels("found")).toStrictEqual(expected.map((l) => `${l}0`));
    expect(labels("total")).toStrictEqual(expected.map((l) => `${l}1`));
    expect(labels("withheld")).toStrictEqual([
      `{game="alpha-tale",map="south",group="A",filter="A"} 2`,
      `{game="alpha-tale",map="south",group="Z",filter="A"} 1`,
    ]);
    expect(labels("session_active")).toStrictEqual([
      `{game="alpha-tale"} 0`,
      `{game="zeta-saga"} 0`,
    ]);
    expect(labels("game_info").map((l) => l.slice(0, 18))).toStrictEqual([
      `{game="alpha-tale"`,
      `{game="zeta-saga",`,
    ]);
  });

  it("writes a repeated series once", () => {
    const map = (found: number): GameSnapshot["maps"][number] => ({
      map: "old-town",
      filters: [
        { group: "G", filter: "F", found, total: 9, tracked: false, inPreset: false },
        { group: "G", filter: "F", found: 8, total: 9, tracked: false, inPreset: false },
      ],
      withheld: [],
      mismatches: 0,
    });
    const text = renderMapGenieMetrics(
      snapshot({ games: [game({ maps: [map(1)] }), game({ maps: [map(2)], sessionFound: 5 })] }),
    );
    const lines = samples(text);
    expect(new Set(lines.map((l) => l.slice(0, l.lastIndexOf(" ")))).size).toBe(lines.length);
    expect(lines.filter((l) => l.startsWith(`${P}found{`))).toStrictEqual([
      `${P}found{game="example-quest",map="old-town",group="G",filter="F"} 1`,
    ]);
  });

  it("has no account identity", () => {
    const text = renderMapGenieMetrics(
      snapshot({
        games: [
          game({
            maps: [
              {
                map: "old-town",
                filters: [
                  {
                    group: "Collectibles",
                    filter: "Trading Cards",
                    found: 1,
                    total: 2,
                    tracked: true,
                    inPreset: false,
                  },
                ],
                withheld: [{ group: "Collectibles", filter: "Hidden Relics", count: 5 }],
                mismatches: 3,
              },
            ],
            lastReadAt: 1_700_000_000_000,
            needs: [
              {
                achievement: "Card Shark",
                scope: "achievement",
                needs: "2 of the 2 cards",
                need: 2,
                filters: [{ map: "old-town", group: "Collectibles", filter: "Trading Cards" }],
              },
            ],
          }),
        ],
      }),
    );
    const allowed = new Set(["game", "map", "group", "filter", "kind", "result"]);
    // The guide's own words: the row's achievement, its scope and its Needs text.
    const guideLabels: Record<string, string[]> = {
      [`${P}game_info`]: ["title", "guide"],
      [`${P}need`]: ["guide", "achievement", "scope"],
      [`${P}need_filter`]: ["achievement", "scope"],
      [`${P}need_info`]: ["achievement", "scope", "needs"],
    };
    const lines = samples(text);
    expect(lines.length).toBeGreaterThan(20);
    for (const line of lines) {
      const m = /^(game_companion_mapgenie_[a-z_]+)(?:\{(.*)\})? \d+$/.exec(line);
      expect(m, line).not.toBeNull();
      const names = [...(m?.[2] ?? "").matchAll(/(?:^|,)([a-z_]+)="/g)].map((x) => x[1]);
      for (const name of names) {
        const ok =
          allowed.has(name as string) ||
          (guideLabels[m?.[1] as string] ?? []).includes(name as string);
        expect(ok, line).toBe(true);
      }
    }
  });

  it("renders game_info only for games with a title", () => {
    const text = renderMapGenieMetrics(
      snapshot({
        games: [
          game({ game: "no-title", title: null, guide: "Some Guide" }),
          game({ game: "no-guide", title: "No Guide Yet", guide: null }),
          game({ game: "both", title: "Both Known", guide: "Both Guide" }),
        ],
      }),
    );
    expect(samples(text).filter((l) => l.startsWith(`${P}game_info`))).toStrictEqual([
      `${P}game_info{game="both",title="Both Known",guide="Both Guide"} 1`,
      `${P}game_info{game="no-guide",title="No Guide Yet",guide=""} 1`,
    ]);
    // A game without a title still has its other series.
    expect(text).toContain(`${P}session_active{game="no-title"} 0\n`);
  });

  describe("needs", () => {
    const quest = game({
      needs: [
        {
          achievement: "Card Shark",
          scope: "achievement",
          needs: "30 of the 40 cards",
          need: 30,
          filters: [
            { map: "old-town", group: "Collectibles", filter: "Trading Cards" },
            { map: "sea", group: "Collectibles", filter: "Trading Cards" },
          ],
        },
        {
          achievement: "Card Shark",
          scope: "100%",
          needs: "3 complete card sets",
          need: null,
          filters: [{ map: "old-town", group: "Collectibles", filter: "Trading Cards" }],
        },
        {
          achievement: "Sightseer",
          scope: "achievement",
          needs: "12 views",
          need: null,
          filters: [],
        },
      ],
    });

    it("renders a row's need, its filters and its Needs text", () => {
      const text = renderMapGenieMetrics(snapshot({ games: [quest] }));
      const of = (family: string): string[] =>
        samples(text).filter((l) => l.startsWith(`${P}${family}{`));
      expect(of("need")).toStrictEqual([
        `${P}need{game="example-quest",guide="Example Quest Guide",achievement="Card Shark",scope="achievement"} 30`,
      ]);
      expect(of("need_filter")).toStrictEqual([
        `${P}need_filter{game="example-quest",achievement="Card Shark",scope="achievement",map="old-town",group="Collectibles",filter="Trading Cards"} 1`,
        `${P}need_filter{game="example-quest",achievement="Card Shark",scope="achievement",map="sea",group="Collectibles",filter="Trading Cards"} 1`,
        `${P}need_filter{game="example-quest",achievement="Card Shark",scope="100%",map="old-town",group="Collectibles",filter="Trading Cards"} 1`,
      ]);
      expect(of("need_info")).toStrictEqual([
        `${P}need_info{game="example-quest",achievement="Card Shark",scope="achievement",needs="30 of the 40 cards"} 1`,
        `${P}need_info{game="example-quest",achievement="Card Shark",scope="100%",needs="3 complete card sets"} 1`,
        `${P}need_info{game="example-quest",achievement="Sightseer",scope="achievement",needs="12 views"} 1`,
      ]);
    });

    it("names no guide when the game has none, and escapes the guide's words", () => {
      const text = renderMapGenieMetrics(
        snapshot({
          games: [
            game({
              guide: null,
              needs: [
                {
                  achievement: 'The "Big" One\\',
                  scope: "achievement",
                  needs: "1 of 1\nline",
                  need: 1,
                  filters: [{ map: "m", group: "G", filter: "F" }],
                },
              ],
            }),
          ],
        }),
      );
      expect(text).toContain(
        `${P}need{game="example-quest",guide="",achievement="The \\"Big\\" One\\\\",scope="achievement"} 1\n`,
      );
      expect(text).toContain(
        `${P}need_info{game="example-quest",achievement="The \\"Big\\" One\\\\",scope="achievement",needs="1 of 1\\nline"} 1\n`,
      );
    });

    it("orders the games and keeps each game's rows in the table's order", () => {
      const row = (achievement: string): GameSnapshot["needs"][number] => ({
        achievement,
        scope: "achievement",
        needs: "1",
        need: 1,
        filters: [],
      });
      const text = renderMapGenieMetrics(
        snapshot({
          games: [
            game({ game: "zeta-saga", needs: [row("Zed"), row("Alpha")] }),
            game({ game: "alpha-tale", needs: [row("Omega")] }),
          ],
        }),
      );
      expect(
        samples(text)
          .filter((l) => l.startsWith(`${P}need{`))
          .map((l) => /game="([^"]+)".*achievement="([^"]+)"/.exec(l)?.slice(1, 3).join(" ")),
      ).toStrictEqual(["alpha-tale Omega", "zeta-saga Zed", "zeta-saga Alpha"]);
    });
  });
});
