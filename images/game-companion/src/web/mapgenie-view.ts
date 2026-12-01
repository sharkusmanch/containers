import type {
  MapGenieBlock,
  MapGenieFilterView,
  MapGenieGameView,
  MapGenieProgressResponse,
} from "../shared/types.js";
import type { Api } from "./api.js";
import type { StorageLike } from "./state.js";

/** Which of a game's filters the panel lists. */
export type FilterSet = "preset" | "tracked" | "all";

export const FILTER_SET_STORAGE_KEY = "game-companion:v1:mapgenie-set";
/** How often the open panel reads the server again; the closed panel reads nothing. */
export const MAPGENIE_REFRESH_MS = 60_000;

const FILTER_SETS: readonly FilterSet[] = ["preset", "tracked", "all"];
const SET_LABEL: Record<FilterSet, string> = { preset: "Preset", tracked: "Tracked", all: "All" };
const BLOCKED_TEXT: Record<MapGenieBlock, string> = {
  signin: "Map Genie sign-in failed: check the password",
  challenge: "Map Genie asked for a challenge: open mapgenie.io in a browser",
  budget: "Daily Map Genie budget used",
};

export function loadFilterSet(storage: StorageLike | null | undefined): FilterSet {
  try {
    const raw = storage?.getItem(FILTER_SET_STORAGE_KEY);
    return FILTER_SETS.find((set) => set === raw) ?? "preset";
  } catch {
    return "preset";
  }
}

export function saveFilterSet(storage: StorageLike | null | undefined, set: FilterSet): void {
  try {
    storage?.setItem(FILTER_SET_STORAGE_KEY, set);
  } catch {
    // Storage may be blocked or full; the choice just will not persist.
  }
}

/**
 * The filters of `game` to list for the chosen set, and the set they come from: an empty preset
 * falls back to the tracked filters, and empty tracked filters to all of them.
 */
export function filtersFor(
  game: MapGenieGameView,
  chosen: FilterSet,
): { set: FilterSet; filters: MapGenieFilterView[] } {
  if (chosen === "preset") {
    const filters = game.filters.filter((f) => f.inPreset);
    if (filters.length > 0) return { set: "preset", filters };
  }
  if (chosen !== "all") {
    const filters = game.filters.filter((f) => f.tracked);
    if (filters.length > 0) return { set: "tracked", filters };
  }
  return { set: "all", filters: game.filters };
}

/**
 * How long ago a game was read, in whole units rounded down: "just now" under a minute (and for
 * a time ahead of this clock), minutes under 90 minutes, hours under 48 hours, days after that.
 * "Not read yet" without a time.
 */
export function lastReadText(lastReadAt: string | null, now: number): string {
  const at = lastReadAt === null ? Number.NaN : Date.parse(lastReadAt);
  if (Number.isNaN(at)) return "Not read yet";
  const minutes = Math.floor((now - at) / 60_000);
  if (minutes < 1) return "Last read just now";
  if (minutes < 90) return `Last read ${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `Last read ${hours} h ago`;
  return `Last read ${Math.floor(hours / 24)} days ago`;
}

/** "+3 this session", "−2 this session" (finds can be unmarked); null when nothing changed. */
export function sessionText(found: number): string | null {
  if (found > 0) return `+${found} this session`;
  if (found < 0) return `\u2212${-found} this session`;
  return null;
}

/** Whether a guide has Map Genie counts to show: an account on the server and a game linked. */
export function hasMapGenie(
  data: MapGenieProgressResponse | null,
): data is MapGenieProgressResponse {
  return data !== null && data.configured && data.games.length > 0;
}

export interface MapGenieViewOptions {
  api: Pick<Api, "mapgenie">;
  storage?: StorageLike | null;
  now?: () => number;
  setInterval?: typeof setInterval;
  clearInterval?: typeof clearInterval;
  /** While it answers true (signed out) nothing is asked. */
  paused?: () => boolean;
  /** Told whenever `available()` has changed. */
  onChange?: () => void;
}

export interface MapGenieView {
  element: HTMLElement;
  /** Draws `data` as of `now` (ms). */
  render(data: MapGenieProgressResponse, now: number): void;
  /** Whether the open guide has Map Genie counts, as of the last answer. */
  available(): boolean;
  /** The open guide; a change of guide asks the server once whether it has Map Genie counts. */
  setGuide(hubId: string | null): void;
  /** Shows or hides the panel. Open, it asks at once and then every MAPGENIE_REFRESH_MS. */
  setOpen(open: boolean): void;
  /**
   * The page is shown again, or the network is back: the open panel asks now. So does a closed
   * one whose guide has had no answer yet (a failed or refused first read).
   */
  wake(): void;
  /** No longer paused (signed in again): asks as a wake does. */
  resume(): void;
}

/** The share found as a bar width, 0 to 100. */
function percent(found: number, total: number): number {
  if (!(total > 0) || !(found > 0)) return 0;
  return Math.min(100, (found / total) * 100);
}

/**
 * The Map Genie panel: the open guide's games, each with the time of its last read and its
 * filters' found / total under their groups. Every name comes from Map Genie and is set as text.
 * The requests go to the companion's server, which answers from memory.
 */
export function createMapGenieView(doc: Document, opts: MapGenieViewOptions): MapGenieView {
  const { api } = opts;
  const clock = opts.now ?? Date.now;
  const schedule = opts.setInterval ?? setInterval;
  const cancel = opts.clearInterval ?? clearInterval;

  const el = (tag: string, className: string, text = ""): HTMLElement => {
    const e = doc.createElement(tag);
    e.classList.add(className);
    e.textContent = text;
    return e;
  };

  // The panel is its own scroll container, so a long list scrolls on a small screen.
  const element = el("section", "mg");
  element.setAttribute("aria-label", "Map Genie");
  element.hidden = true;

  let chosen = loadFilterSet(opts.storage);
  const sets = el("div", "mg-sets");
  sets.setAttribute("role", "group");
  sets.setAttribute("aria-label", "Filters shown");
  const setButtons = FILTER_SETS.map((set) => {
    const b = doc.createElement("button");
    b.setAttribute("type", "button");
    b.classList.add("mg-set");
    b.textContent = SET_LABEL[set];
    b.addEventListener("click", () => {
      if (set === chosen) return;
      chosen = set;
      saveFilterSet(opts.storage, set);
      draw();
    });
    sets.append(b);
    return { set, button: b };
  });
  const body = el("div", "mg-body");
  element.append(sets, body);

  // The last answer drawn (or handed to render) and when; null while there is nothing to show.
  let shown: MapGenieProgressResponse | null = null;
  let shownAt = 0;
  // Whether the open guide has Map Genie counts, as of the last answer of the server.
  let has = false;
  let hubId: string | null = null;
  // Numbers the requests; an answer older than the newest request, or for another guide, is dropped.
  let seq = 0;
  // Whether the server has answered for the open guide; until then a wake or a sign-in asks again.
  let answered = false;
  let open = false;
  let timer: ReturnType<typeof setInterval> | undefined;
  let savedScroll = 0;

  function gameSection(game: MapGenieGameView, now: number): HTMLElement {
    const section = el("section", "mg-game");
    const head = el("div", "mg-head");
    head.append(el("h2", "mg-title", game.title ?? game.game));
    const status = el("p", "mg-status");
    status.append(el("span", "mg-read", lastReadText(game.lastReadAt, now)));
    const session = game.sessionActive ? sessionText(game.sessionFound) : null;
    if (session !== null) status.append(el("span", "mg-session", session));
    head.append(status);
    section.append(head);

    if (game.filters.length === 0) {
      section.append(el("p", "mg-empty", "No filters read yet"));
      return section;
    }
    const { set, filters } = filtersFor(game, chosen);
    if (set !== chosen) {
      section.append(
        el("p", "mg-using", `Showing ${SET_LABEL[set]}: no ${SET_LABEL[chosen]} filters`),
      );
    }
    // One section per group, in the order the groups first appear.
    const groups = new Map<string, MapGenieFilterView[]>();
    for (const filter of filters) {
      const rows = groups.get(filter.group);
      if (rows === undefined) groups.set(filter.group, [filter]);
      else rows.push(filter);
    }
    for (const [group, rows] of groups) {
      section.append(el("h3", "mg-group", group));
      const list = el("div", "mg-group-rows");
      for (const filter of rows) {
        const row = el("div", "mg-row");
        row.classList.toggle("mg-done", filter.total > 0 && filter.found >= filter.total);
        const bar = el("div", "mg-bar");
        bar.setAttribute("aria-hidden", "true");
        const fill = el("div", "mg-fill");
        // Through the CSSOM, which the page's style-src 'self' allows (a style attribute is not).
        fill.style.setProperty("width", `${percent(filter.found, filter.total)}%`);
        bar.append(fill);
        row.append(
          el("span", "mg-name", filter.filter),
          el("span", "mg-count", `${filter.found} / ${filter.total}`),
          bar,
        );
        list.append(row);
      }
      section.append(list);
    }
    return section;
  }

  function draw(): void {
    for (const { set, button } of setButtons) {
      button.setAttribute("aria-pressed", set === chosen ? "true" : "false");
    }
    const data = shown;
    const nodes: HTMLElement[] = [];
    if (data !== null) {
      if (data.blocked !== null) nodes.push(el("p", "mg-blocked", BLOCKED_TEXT[data.blocked]));
      for (const game of data.games) nodes.push(gameSection(game, shownAt));
    }
    // Redrawn in place every minute: the reader keeps their place in the list.
    const top = element.scrollTop;
    body.replaceChildren(...nodes);
    element.scrollTop = top;
  }

  function render(data: MapGenieProgressResponse, now: number): void {
    shown = data;
    shownAt = now;
    draw();
  }

  /** Takes an answer of the server (null: the guide is unknown to it). */
  function apply(data: MapGenieProgressResponse | null): void {
    const before = has;
    has = hasMapGenie(data);
    if (hasMapGenie(data)) {
      render(data, clock());
    } else {
      shown = null;
      draw();
    }
    if (has !== before) opts.onChange?.();
  }

  async function read(): Promise<void> {
    const id = hubId;
    if (id === null || opts.paused?.() === true) return;
    seq += 1;
    const mine = seq;
    let data: MapGenieProgressResponse | null;
    try {
      data = await api.mapgenie(id);
    } catch {
      // The last answer stays; only its age moves on.
      if (mine === seq && shown !== null) render(shown, clock());
      return;
    }
    if (mine !== seq) return;
    answered = true;
    apply(data);
  }

  /** Asks when the panel is open, or the open guide has had no answer yet; never in the background. */
  function readIfDue(): void {
    if ((open || !answered) && doc.visibilityState !== "hidden") void read();
  }

  return {
    element,
    render,
    available: () => has,
    setGuide(next) {
      if (next === hubId) return;
      hubId = next;
      // An answer on its way is for the guide that was open.
      seq += 1;
      answered = false;
      savedScroll = 0;
      apply(null);
      void read();
    },
    setOpen(next) {
      if (next === open) return;
      open = next;
      if (open) {
        element.hidden = false;
        // A browser may reset the scroll position of an element that is not rendered.
        element.scrollTop = savedScroll;
        void read();
        timer = schedule(() => {
          // A firing after the close, or in the background (the wake reads then), asks nothing.
          if (open && doc.visibilityState !== "hidden") void read();
        }, MAPGENIE_REFRESH_MS);
      } else {
        savedScroll = element.scrollTop;
        element.hidden = true;
        cancel(timer);
        timer = undefined;
      }
    },
    wake: readIfDue,
    resume: readIfDue,
  };
}
