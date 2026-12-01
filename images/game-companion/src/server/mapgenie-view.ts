import type {
  MapGenieBlock,
  MapGenieFilterView,
  MapGenieGameView,
  MapGenieProgressResponse,
} from "../shared/types.js";
import type { GameSnapshot, MapGenieSnapshot } from "./mapgenie-metrics.js";

/** By code unit, so the order is the same on every host. */
const compare = (a: string, b: string): number => (a < b ? -1 : a > b ? 1 : 0);

/** A game's filters summed across its maps by (group, filter); sorted by group, then filter. */
function filtersOf(game: GameSnapshot): MapGenieFilterView[] {
  // Two levels, so no pair of titles can run together into another pair's key.
  const groups = new Map<string, Map<string, MapGenieFilterView>>();
  for (const map of game.maps) {
    for (const f of map.filters) {
      let filters = groups.get(f.group);
      if (!filters) {
        filters = new Map();
        groups.set(f.group, filters);
      }
      const sum = filters.get(f.filter);
      if (sum) {
        sum.found += f.found;
        sum.total += f.total;
        sum.tracked ||= f.tracked;
        sum.inPreset ||= f.inPreset;
      } else {
        filters.set(f.filter, {
          group: f.group,
          filter: f.filter,
          found: f.found,
          total: f.total,
          tracked: f.tracked,
          inPreset: f.inPreset,
        });
      }
    }
  }
  return [...groups.values()]
    .flatMap((filters) => [...filters.values()])
    .sort((a, b) => compare(a.group, b.group) || compare(a.filter, b.filter));
}

/** Null before any read, and for a time that is no date: `toISOString` throws on those. */
function isoOf(ms: number | null): string | null {
  if (ms === null) return null;
  const date = new Date(ms);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
}

const gameView = (game: GameSnapshot): MapGenieGameView => ({
  game: game.game,
  title: game.title,
  lastReadAt: isoOf(game.lastReadAt),
  sessionActive: game.sessionActive,
  sessionFound: game.sessionFound,
  filters: filtersOf(game),
  needs: game.needs.map((n) => ({ ...n, filters: n.filters.map((f) => ({ ...f })) })),
});

/** A game no read has been made of yet. */
const unread = (slug: string): MapGenieGameView => ({
  game: slug,
  title: null,
  lastReadAt: null,
  sessionActive: false,
  sessionFound: 0,
  filters: [],
  needs: [],
});

function blockOf(snapshot: MapGenieSnapshot): MapGenieBlock | null {
  if (snapshot.signinBlocked) return "signin";
  if (snapshot.challengeBlocked) return "challenge";
  if (snapshot.budgetExhausted) return "budget";
  return null;
}

/**
 * A guide's Map Genie progress as the page is given it: every game of `slugs`, in that order. A
 * game the snapshot does not hold yet (no read so far) is listed empty, so the page can show the
 * guide has Map Genie counts before the first read. A null snapshot is a server with no Map Genie
 * account, and lists no game. It only reshapes what it is handed; nothing here reads Map Genie.
 */
export function mapgenieView(
  snapshot: MapGenieSnapshot | null,
  slugs: string[],
): MapGenieProgressResponse {
  if (snapshot === null) return { configured: false, blocked: null, games: [] };
  const bySlug = new Map(snapshot.games.map((g) => [g.game, g]));
  const games = slugs.map((slug) => {
    const game = bySlug.get(slug);
    return game ? gameView(game) : unread(slug);
  });
  return { configured: true, blocked: blockOf(snapshot), games };
}
