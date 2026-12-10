import type { MapGenieNeedView } from "../shared/types.js";
import type { CanarySnapshot } from "./mapgenie-canary.js";
import type { RequestKind, RequestResult } from "./mapgenie-http.js";
import type { MapProgress } from "./mapgenie-parse.js";

/** One Map Genie game, as the metrics show it. `lastReadAt` is in milliseconds. */
export interface GameSnapshot {
  game: string;
  title: string | null;
  guide: string | null;
  maps: MapProgress[];
  lastReadAt: number | null;
  sessionActive: boolean;
  sessionFound: number;
  /** The guide's Filters for Achievements rows against the last read; empty with none. */
  needs: MapGenieNeedView[];
}

export interface MapGenieSnapshot {
  games: GameSnapshot[];
  requests: { kind: RequestKind; result: RequestResult; value: number }[];
  signinBlocked: boolean;
  challengeBlocked: boolean;
  budgetExhausted: boolean;
  /** The canary's last check; absent (or never made) writes no canary samples. */
  canary?: CanarySnapshot;
}

const PREFIX = "game_companion_mapgenie_";
const KINDS: readonly RequestKind[] = ["page", "map_data", "user", "login"];
const RESULTS: readonly RequestResult[] = ["ok", "error", "rejected"];

type Labels = readonly (readonly [name: string, value: string])[];
interface Sample {
  labels: Labels;
  value: number;
}

/** A label value in the text format: backslash first, so the other escapes are not doubled. */
const escape = (value: string): string =>
  value.replace(/\\/g, "\\\\").replace(/"/g, '\\"').replace(/\n/g, "\\n");

/**
 * One family: its HELP and TYPE lines, then its samples. The two lines are written even with no
 * samples, so the families a dashboard asks for are always declared. A repeated label set is
 * written once (the first wins), because a scrape must not carry the same series twice.
 */
function family(
  name: string,
  type: "gauge" | "counter",
  help: string,
  samples: readonly Sample[],
): string {
  const full = PREFIX + name;
  let out = `# HELP ${full} ${help}\n# TYPE ${full} ${type}\n`;
  const seen = new Set<string>();
  for (const { labels, value } of samples) {
    const set = labels.map(([k, v]) => `${k}="${escape(v)}"`).join(",");
    if (seen.has(set)) continue;
    seen.add(set);
    out += `${full}${set === "" ? "" : `{${set}}`} ${value}\n`;
  }
  return out;
}

const flag = (name: string, help: string, on: boolean): string =>
  family(name, "gauge", help, [{ labels: [], value: on ? 1 : 0 }]);

/** Orders by code unit, so the text does not depend on the process locale. */
const compare = (a: string, b: string): number => (a < b ? -1 : a > b ? 1 : 0);

interface Row {
  game: string;
  map: string;
  group: string;
  filter: string;
}

const byRow = (a: Row, b: Row): number =>
  compare(a.game, b.game) ||
  compare(a.map, b.map) ||
  compare(a.group, b.group) ||
  compare(a.filter, b.filter);

const rowLabels = (r: Row): Labels => [
  ["game", r.game],
  ["map", r.map],
  ["group", r.group],
  ["filter", r.filter],
];

/**
 * Map Genie progress and health as Prometheus text. `null` means Map Genie is not configured,
 * and renders `configured 0` alone. Labels carry game and map slugs and filter titles only:
 * nothing of the account.
 */
export function renderMapGenieMetrics(s: MapGenieSnapshot | null): string {
  const configured = (on: boolean): string =>
    flag("configured", "1 when Map Genie progress is enabled.", on);
  if (s === null) return configured(false);

  const games = [...s.games].sort((a, b) => compare(a.game, b.game));
  const filters = games
    .flatMap((g) =>
      g.maps.flatMap((m) => m.filters.map((f) => ({ game: g.game, map: m.map, ...f }))),
    )
    .sort(byRow);
  const withheld = games
    .flatMap((g) =>
      g.maps.flatMap((m) => m.withheld.map((w) => ({ game: g.game, map: m.map, ...w }))),
    )
    .sort(byRow);
  const perFilter = (value: (f: (typeof filters)[number]) => number): Sample[] =>
    filters.map((f) => ({ labels: rowLabels(f), value: value(f) }));
  const perGame = (value: (g: GameSnapshot) => number): Sample[] =>
    games.map((g) => ({ labels: [["game", g.game]], value: value(g) }));
  // In the table's order within a game: the rows are the guide's, not sorted by name.
  const needs = games.flatMap((g) => g.needs.map((n) => ({ g, n })));
  const rowOf = (g: GameSnapshot, n: MapGenieNeedView): Labels => [
    ["game", g.game],
    ["achievement", n.achievement],
    ["scope", n.scope],
  ];

  const counts = new Map<string, number>();
  for (const r of s.requests) {
    const key = `${r.kind}/${r.result}`;
    counts.set(key, (counts.get(key) ?? 0) + r.value);
  }

  return (
    configured(true) +
    family(
      "game_info",
      "gauge",
      "Always 1; names a Map Genie game and the guide it belongs to.",
      games.flatMap((g) =>
        g.title === null
          ? []
          : [
              {
                labels: [
                  ["game", g.game],
                  ["title", g.title],
                  ["guide", g.guide ?? ""],
                ],
                value: 1,
              },
            ],
      ),
    ) +
    family(
      "found",
      "gauge",
      "Locations marked found in a filter.",
      perFilter((f) => f.found),
    ) +
    family(
      "total",
      "gauge",
      "Locations in a filter.",
      perFilter((f) => f.total),
    ) +
    family(
      "tracked",
      "gauge",
      "1 when the filter is a tracked category.",
      perFilter((f) => (f.tracked ? 1 : 0)),
    ) +
    family(
      "in_preset",
      "gauge",
      "1 when the filter is in the chosen preset.",
      perFilter((f) => (f.inPreset ? 1 : 0)),
    ) +
    family(
      "withheld",
      "gauge",
      "Locations in a filter that the map does not publish.",
      withheld.map((w) => ({ labels: rowLabels(w), value: w.count })),
    ) +
    family(
      "need",
      "gauge",
      "The count an achievement needs, for a guide row that is a plain count of its markers or a counted sets row.",
      needs.flatMap(({ g, n }) =>
        n.need === null
          ? []
          : [
              {
                labels: [
                  ["game", g.game],
                  ["guide", g.guide ?? ""],
                  ["achievement", n.achievement],
                  ["scope", n.scope],
                ],
                value: n.need,
              },
            ],
      ),
    ) +
    family(
      "need_filter",
      "gauge",
      "Always 1; a filter on a map whose found locations count toward a guide row.",
      needs.flatMap(({ g, n }) =>
        n.filters.map((f) => ({
          labels: [...rowOf(g, n), ["map", f.map], ["group", f.group], ["filter", f.filter]],
          value: 1,
        })),
      ),
    ) +
    family(
      "need_info",
      "gauge",
      "Always 1; a guide row the map can count, with its Needs text.",
      needs.map(({ g, n }) => ({ labels: [...rowOf(g, n), ["needs", n.needs]], value: 1 })),
    ) +
    family(
      "last_read_timestamp_seconds",
      "gauge",
      "Unix time of the last successful read of a game.",
      games.flatMap((g) =>
        g.lastReadAt === null
          ? []
          : [{ labels: [["game", g.game]], value: Math.floor(g.lastReadAt / 1000) }],
      ),
    ) +
    family(
      "session_active",
      "gauge",
      "1 while the game is being played.",
      perGame((g) => (g.sessionActive ? 1 : 0)),
    ) +
    family(
      "session_found",
      "gauge",
      "Locations found since the current or latest session began.",
      perGame((g) => g.sessionFound),
    ) +
    family(
      "requests_total",
      "counter",
      "Requests made to Map Genie, by kind and result.",
      KINDS.flatMap((kind) =>
        RESULTS.map((result) => ({
          labels: [
            ["kind", kind],
            ["result", result],
          ],
          value: counts.get(`${kind}/${result}`) ?? 0,
        })),
      ),
    ) +
    flag("signin_blocked", "1 while Map Genie sign-in is blocked.", s.signinBlocked) +
    flag("challenge_blocked", "1 while reads are stopped after a bot check.", s.challengeBlocked) +
    flag("budget_exhausted", "1 when the daily request budget is used up.", s.budgetExhausted) +
    canaryFamilies(s.canary)
  );
}

/** The canary's families, declared always; samples only once a check has been made. */
function canaryFamilies(c: CanarySnapshot | undefined): string {
  const known = c !== undefined && c.result !== null && c.checkedAt !== null ? c : null;
  const one = (value: (k: CanarySnapshot) => number): Sample[] =>
    known === null ? [] : [{ labels: [], value: value(known) }];
  return (
    family(
      "canary_ok",
      "gauge",
      "1 when the last anonymous check got Map Genie's sign-in form.",
      one((k) => (k.result === "ok" ? 1 : 0)),
    ) +
    family(
      "canary_challenged",
      "gauge",
      "1 when the last anonymous check got a bot-check page.",
      one((k) => (k.result === "challenge" ? 1 : 0)),
    ) +
    family(
      "canary_last_check_timestamp_seconds",
      "gauge",
      "Unix time of the last anonymous check of Map Genie.",
      one((k) => Math.floor((k.checkedAt ?? 0) / 1000)),
    )
  );
}
