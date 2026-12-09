/**
 * Parsers for Map Genie's public pages and a signed-in user's map data, and the per-filter count of finds.
 * Pure functions: nothing here fetches. Errors carry fixed text and never quote the page or the response.
 */

export class MapGenieShapeError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "MapGenieShapeError";
  }
}

export interface MapCategory {
  id: number;
  group: string;
  title: string;
  premium: boolean;
  /** The marker count the map page lists. */
  count: number;
}

export interface MapPage {
  gameTitle: string;
  mapId: number;
  categories: MapCategory[];
}

export interface MapMarkers {
  /** Location id → category id. */
  locations: Map<number, number>;
  /** Category id → marker count, for premium filters whose markers the public data leaves out. */
  withheld: Map<number, number>;
}

export interface UserData {
  found: Set<number>;
  tracked: Set<number>;
  presets: { title: string; categories: number[]; demo: boolean }[];
}

export interface FilterCount {
  group: string;
  filter: string;
  found: number;
  total: number;
  tracked: boolean;
  inPreset: boolean;
}

export interface WithheldCount {
  group: string;
  filter: string;
  count: number;
}

export interface MapProgress {
  map: string;
  filters: FilterCount[];
  withheld: WithheldCount[];
  mismatches: number;
}

/**
 * Text that marks a bot-check page served in place of the one asked for: Cloudflare's, a CAPTCHA,
 * or Fastly's "Client Challenge" (a 200 whose scripts load from `/_fs-ch-<id>/`; seen 2026-12-08).
 */
export const CHALLENGE =
  /captcha|turnstile|cf-chl|challenge-platform|just a moment|attention required|<title>\s*client challenge|\/_fs-ch-/i;

const NO_GROUP = "(no group)";

type Json = Record<string, unknown>;

function isObject(value: unknown): value is Json {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value);
}

function isIntList(value: unknown): value is number[] {
  return Array.isArray(value) && value.every(isInt);
}

/** Game slug → its map slugs, in sitemap order. Every game listed, even one without maps. */
export function parseSitemap(xml: string): Map<string, string[]> {
  const games = new Map<string, string[]>();
  let anyMap = false;
  for (const [, loc] of xml.matchAll(/<loc>\s*([^<\s]+)\s*<\/loc>/g)) {
    const m = /^https:\/\/mapgenie\.io\/([a-z0-9-]+)(?:\/maps\/([a-z0-9-]+))?\/?$/.exec(loc ?? "");
    const game = m?.[1];
    if (game === undefined) continue;
    let maps = games.get(game);
    if (!maps) games.set(game, (maps = []));
    const map = m?.[2];
    if (map === undefined) continue;
    anyMap = true;
    if (!maps.includes(map)) maps.push(map);
  }
  if (!anyMap) throw new MapGenieShapeError("no /<game>/maps/<map> URLs in the sitemap");
  return games;
}

/** The index just past the bracket that closes the one at `start`, or -1 when it never closes. */
function endOfValue(text: string, start: number): number {
  let depth = 0;
  let inString = false;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (inString) {
      if (ch === "\\") i++;
      else if (ch === '"') inString = false;
    } else if (ch === '"') inString = true;
    else if (ch === "{" || ch === "[") depth++;
    else if ((ch === "}" || ch === "]") && --depth === 0) return i + 1;
  }
  return -1;
}

/** The JSON object or array assigned to `window.<name>` in a page's inline script. */
function decode(html: string, name: "mapData" | "game"): unknown {
  const m = new RegExp(`window\\.${name}\\s*=(?!=)\\s*`).exec(html);
  if (!m) throw new MapGenieShapeError(`window.${name} not found`);
  const start = m.index + m[0].length;
  const end = /[{[]/.test(html.charAt(start)) ? endOfValue(html, start) : -1;
  if (end === -1) throw new MapGenieShapeError(`window.${name} is not decodable JSON`);
  try {
    return JSON.parse(html.slice(start, end));
  } catch {
    throw new MapGenieShapeError(`window.${name} is not decodable JSON`);
  }
}

/** A map page's game title, map id and filters. Each page lists only the filters on that map. */
export function parseMapPage(html: string): MapPage {
  const data = decode(html, "mapData");
  if (!isObject(data) || !isObject(data.map))
    throw new MapGenieShapeError("window.mapData has no map");
  const mapId = data.map.id;
  if (!isInt(mapId)) throw new MapGenieShapeError("window.mapData.map has no integer id");
  const raw = data.categories;
  if (!isObject(raw) && !Array.isArray(raw))
    throw new MapGenieShapeError("window.mapData has no categories");
  const game = decode(html, "game");
  if (!isObject(game) || typeof game.title !== "string" || !game.title)
    throw new MapGenieShapeError("window.game has no title");

  const groups = new Map<unknown, string>();
  for (const g of Array.isArray(data.groups) ? data.groups : []) {
    if (isObject(g)) groups.set(g.id, typeof g.title === "string" && g.title ? g.title : NO_GROUP);
  }
  const cats = (Array.isArray(raw) ? (raw as unknown[]) : Object.values(raw)).filter(isObject);
  // A renamed key would otherwise read as a page with no filters, zero counts or no groups.
  if (cats.length > 0) {
    for (const key of ["title", "locations_count", "group_id"] as const) {
      if (!cats.some((c) => key in c))
        throw new MapGenieShapeError(`no category in window.mapData has ${key}`);
    }
    if (groups.size > 0 && !cats.some((c) => groups.has(c.group_id)))
      throw new MapGenieShapeError("no category's group_id matches window.mapData.groups");
  }
  const categories: MapCategory[] = [];
  for (const c of cats) {
    if (typeof c.title !== "string" || !c.title || !isInt(c.id)) continue;
    categories.push({
      id: c.id,
      group: groups.get(c.group_id) ?? NO_GROUP,
      title: c.title,
      premium: Boolean(c.premium),
      count: isInt(c.locations_count) ? c.locations_count : 0,
    });
  }
  return { gameTitle: game.title, mapId, categories };
}

/** A map's markers, from the body of its public data endpoint. */
export function parseMapData(text: string): MapMarkers {
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    throw new MapGenieShapeError("the map data is not JSON");
  }
  if (!isObject(data) || !Array.isArray(data.locations))
    throw new MapGenieShapeError("the map data has no locations list");
  const locations = new Map<number, number>();
  for (const loc of data.locations as unknown[]) {
    if (!isObject(loc) || !isInt(loc.id) || !isInt(loc.category_id))
      throw new MapGenieShapeError("a location in the map data has no integer id or category_id");
    locations.set(loc.id, loc.category_id);
  }
  const withheld = new Map<number, number>();
  // PHP sends an empty map as [] (the only form seen), and a count may come as a digit string.
  // Anything empty counts as no map at all: null, false, 0 and "" as well as [] and {}.
  const pro = data.proCategoryLocationCounts;
  const none = !pro || (Array.isArray(pro) && pro.length === 0);
  if (!none && !isObject(pro))
    throw new MapGenieShapeError("the map data's proCategoryLocationCounts is not an object");
  for (const [key, value] of none ? [] : Object.entries(pro as Record<string, unknown>)) {
    const count = typeof value === "string" && /^\d+$/.test(value) ? Number(value) : value;
    if (!/^\d+$/.test(key) || !isInt(count))
      throw new MapGenieShapeError(
        "the map data's proCategoryLocationCounts is not {category id: count}",
      );
    withheld.set(Number(key), count);
  }
  return { locations, withheld };
}

/** The signed-in user's finds, tracked categories and presets for one map. Only the finds are required. */
export function parseUserData(data: unknown): UserData {
  if (!isObject(data)) throw new MapGenieShapeError("the user's map data is not an object");
  const locs = data.locations;
  const found = new Set<number>();
  if (isObject(locs)) {
    // {"<id>": true, …}
    for (const [key, value] of Object.entries(locs)) {
      if (value && /^\d+$/.test(key)) found.add(Number(key));
    }
  } else if (isIntList(locs)) {
    // PHP's empty array when there are no finds.
    for (const id of locs) found.add(id);
  } else {
    throw new MapGenieShapeError("the user's map data has no locations");
  }
  const tracked = new Set(isIntList(data.trackedCategoryIds) ? data.trackedCategoryIds : []);
  const presets: UserData["presets"] = [];
  for (const p of Array.isArray(data.presets) ? (data.presets as unknown[]) : []) {
    if (!isObject(p) || !isInt(p.id) || typeof p.title !== "string" || !isIntList(p.categories))
      continue;
    presets.push({ title: p.title, categories: p.categories, demo: Boolean(p.is_demo_preset) });
  }
  return { found, tracked, presets };
}

const PRESET_TITLE = /^(mythic|achievements)(?: \(v(\d+(?:\.\d+)*)\))?$/i;

function compareVersions(a: number[], b: number[]): number {
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const diff = (a[i] ?? 0) - (b[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

/**
 * The category ids of the preset that marks what counts: the non-demo preset titled "Mythic" or "Achievements"
 * (any case), optionally with " (v<version>)". The highest version wins, no suffix being version 0, and a tie goes
 * to "Mythic". Null when there is none.
 */
export function choosePreset(presets: UserData["presets"]): Set<number> | null {
  let best: { version: number[]; mythic: boolean; categories: number[] } | null = null;
  for (const preset of presets) {
    if (preset.demo) continue;
    const m = PRESET_TITLE.exec(preset.title);
    if (!m) continue;
    const version = (m[2] ?? "0").split(".").map(Number);
    const mythic = m[1]?.toLowerCase() === "mythic";
    const order = best ? compareVersions(version, best.version) : 1;
    if (order > 0 || (order === 0 && mythic && !best?.mythic))
      best = { version, mythic, categories: preset.categories };
  }
  return best ? new Set(best.categories) : null;
}

/** A tag's attributes, names lower-cased. Attribute order varies, so callers look them up by name. */
function attributes(tag: string): Map<string, string> {
  const out = new Map<string, string>();
  const pattern = /([^\s"'<>/=]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))/g;
  for (const m of tag.matchAll(pattern)) {
    const name = (m[1] ?? "").toLowerCase();
    if (!out.has(name)) out.set(name, m[2] ?? m[3] ?? m[4] ?? "");
  }
  return out;
}

/** The value of `want` on the first `<tag>` whose name attribute is `name`. */
function tagValue(html: string, tag: string, name: string, want: string): string | undefined {
  for (const m of html.matchAll(new RegExp(`<${tag}\\b[^>]*>`, "gi"))) {
    const attrs = attributes(m[0].slice(tag.length + 1));
    if (attrs.get("name") === name) return attrs.get(want);
  }
  return undefined;
}

/** The login form's CSRF token: the _token hidden input, else the csrf-token meta tag. */
export function loginToken(html: string): string | null {
  return (
    tagValue(html, "input", "_token", "value") ||
    tagValue(html, "meta", "csrf-token", "content") ||
    null
  );
}

/**
 * Found and total per filter on one map. A filter whose markers Map Genie withholds from the public data is
 * listed in `withheld` and not counted. `mismatches` is how many counted categories have a total that differs
 * from the map page's own count.
 */
export function countMap(
  map: string,
  page: MapPage,
  markers: MapMarkers,
  user: UserData,
  preset: Set<number> | null,
): MapProgress {
  const totals = new Map<number, { found: number; total: number }>();
  for (const [location, category] of markers.locations) {
    let entry = totals.get(category);
    if (!entry) totals.set(category, (entry = { found: 0, total: 0 }));
    entry.total++;
    if (user.found.has(location)) entry.found++;
  }

  const filters = new Map<string, FilterCount>();
  const withheld = new Map<string, WithheldCount>();
  let mismatches = 0;
  for (const c of page.categories) {
    const key = JSON.stringify([c.group, c.title]);
    const { found, total } = totals.get(c.id) ?? { found: 0, total: 0 };
    // Withheld: named in the map data, or a premium filter with fewer public markers than its page lists.
    const hidden = markers.withheld.get(c.id) ?? (c.premium && total < c.count ? c.count : null);
    if (hidden !== null) {
      const entry = withheld.get(key);
      if (entry) entry.count += hidden;
      else withheld.set(key, { group: c.group, filter: c.title, count: hidden });
      continue;
    }
    if (total !== c.count) mismatches++;
    const tracked = user.tracked.has(c.id);
    const inPreset = preset?.has(c.id) ?? false;
    const entry = filters.get(key);
    if (entry) {
      entry.found += found;
      entry.total += total;
      entry.tracked ||= tracked;
      entry.inPreset ||= inPreset;
    } else {
      filters.set(key, { group: c.group, filter: c.title, found, total, tracked, inPreset });
    }
  }
  const byName = (a: { group: string; filter: string }, b: { group: string; filter: string }) =>
    a.group.localeCompare(b.group) || a.filter.localeCompare(b.filter);
  return {
    map,
    filters: [...filters.values()].sort(byName),
    withheld: [...withheld.values()].sort(byName),
    mismatches,
  };
}
