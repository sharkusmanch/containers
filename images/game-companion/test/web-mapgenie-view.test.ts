// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  FILTER_SET_STORAGE_KEY,
  MAPGENIE_REFRESH_MS,
  createMapGenieView,
  filtersFor,
  hasMapGenie,
  lastReadText,
  loadFilterSet,
  saveFilterSet,
  type MapGenieViewOptions,
} from "../src/web/mapgenie-view.js";
import { ApiError } from "../src/web/api.js";
import type {
  MapGenieFilterView,
  MapGenieGameView,
  MapGenieProgressResponse,
} from "../src/shared/types.js";

const NOW = Date.parse("2026-11-30T12:00:00.000Z");

const f = (
  group: string,
  filter: string,
  found: number,
  total: number,
  flags: { tracked?: boolean; inPreset?: boolean } = {},
): MapGenieFilterView => ({
  group,
  filter,
  found,
  total,
  tracked: flags.tracked ?? false,
  inPreset: flags.inPreset ?? false,
});

const game = (over: Partial<MapGenieGameView> = {}): MapGenieGameView => ({
  game: "example-quest",
  title: "Example Quest",
  lastReadAt: "2026-11-30T11:53:10.000Z",
  sessionActive: false,
  sessionFound: 0,
  filters: [
    f("Collectibles", "Lanterns", 3, 12, { tracked: true, inPreset: true }),
    f("Collectibles", "Old Coins", 8, 8, { tracked: true, inPreset: true }),
    f("Locations", "Camps", 1, 5, { tracked: true }),
    f("Locations", "Caves", 0, 9),
  ],
  needs: [],
  ...over,
});

const response = (over: Partial<MapGenieProgressResponse> = {}): MapGenieProgressResponse => ({
  configured: true,
  blocked: null,
  games: [game()],
  ...over,
});

function memory(initial: Record<string, string> = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => void data.set(k, v),
  };
}

const flush = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 0));

const texts = (root: ParentNode, selector: string): (string | null)[] =>
  [...root.querySelectorAll(selector)].map((e) => e.textContent);
const setButtons = (root: ParentNode): HTMLButtonElement[] => [
  ...root.querySelectorAll<HTMLButtonElement>(".mg-set"),
];
const pressed = (root: ParentNode): (string | null)[] =>
  setButtons(root)
    .filter((b) => b.getAttribute("aria-pressed") === "true")
    .map((b) => b.textContent);

/** A view on an API that answers `value()` and counts the calls. */
function harness(
  value: () => MapGenieProgressResponse | null = () => response(),
  extra: Partial<MapGenieViewOptions> = {},
) {
  const calls: string[] = [];
  const timers: { fn: () => void; ms: number; cleared: boolean }[] = [];
  const changes: boolean[] = [];
  const view = createMapGenieView(document, {
    api: {
      mapgenie: async (hubId) => {
        calls.push(hubId);
        return value();
      },
    },
    storage: memory(),
    now: () => NOW,
    setInterval: ((fn: () => void, ms: number) => {
      timers.push({ fn, ms, cleared: false });
      return timers.length;
    }) as unknown as typeof setInterval,
    clearInterval: ((id: number) => {
      const timer = timers[id - 1];
      if (timer !== undefined) timer.cleared = true;
    }) as unknown as typeof clearInterval,
    onChange: () => changes.push(view.available()),
    ...extra,
  });
  const running = () => timers.filter((t) => !t.cleared);
  return { view, calls, timers, running, changes };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("loadFilterSet / saveFilterSet", () => {
  it("defaults to the preset", () => {
    expect(loadFilterSet(memory())).toBe("preset");
    expect(loadFilterSet(null)).toBe("preset");
    expect(loadFilterSet(memory({ [FILTER_SET_STORAGE_KEY]: "nonsense" }))).toBe("preset");
  });

  it("round-trips each choice", () => {
    for (const set of ["preset", "tracked", "all"] as const) {
      const storage = memory();
      saveFilterSet(storage, set);
      expect(loadFilterSet(storage)).toBe(set);
    }
  });

  it("survives a storage that throws", () => {
    const broken = {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("full");
      },
    };
    expect(loadFilterSet(broken)).toBe("preset");
    expect(() => saveFilterSet(broken, "all")).not.toThrow();
  });
});

describe("filtersFor", () => {
  const names = (list: MapGenieFilterView[]): string[] => list.map((x) => x.filter);

  it("gives the chosen set when it has filters", () => {
    expect(filtersFor(game(), "preset").set).toBe("preset");
    expect(names(filtersFor(game(), "preset").filters)).toEqual(["Lanterns", "Old Coins"]);
    expect(names(filtersFor(game(), "tracked").filters)).toEqual([
      "Lanterns",
      "Old Coins",
      "Camps",
    ]);
    expect(names(filtersFor(game(), "all").filters)).toHaveLength(4);
  });

  it("falls back from an empty preset to tracked, then to all", () => {
    const noPreset = game({
      filters: [f("A", "one", 0, 1, { tracked: true }), f("A", "two", 0, 1)],
    });
    expect(filtersFor(noPreset, "preset").set).toBe("tracked");
    expect(names(filtersFor(noPreset, "preset").filters)).toEqual(["one"]);
    const neither = game({ filters: [f("A", "one", 0, 1), f("A", "two", 0, 1)] });
    expect(filtersFor(neither, "preset").set).toBe("all");
    expect(filtersFor(neither, "tracked").set).toBe("all");
    expect(names(filtersFor(neither, "tracked").filters)).toEqual(["one", "two"]);
  });

  it("never falls back from tracked to the preset", () => {
    const presetOnly = game({ filters: [f("A", "one", 0, 1, { inPreset: true })] });
    expect(filtersFor(presetOnly, "tracked").set).toBe("all");
  });

  it("stays on all for a game with no filters", () => {
    expect(filtersFor(game({ filters: [] }), "preset")).toEqual({ set: "all", filters: [] });
  });
});

describe("lastReadText", () => {
  const MIN = 60_000;
  const HOUR = 60 * MIN;
  const ago = (ms: number): string => lastReadText(new Date(NOW - ms).toISOString(), NOW);

  it.each([
    [0, "Last read just now"],
    [MIN - 1, "Last read just now"],
    [MIN, "Last read 1 min ago"],
    [6 * MIN + 50_000, "Last read 6 min ago"],
    [90 * MIN - 1, "Last read 89 min ago"],
    [90 * MIN, "Last read 1 h ago"],
    [2 * HOUR - 1, "Last read 1 h ago"],
    [2 * HOUR, "Last read 2 h ago"],
    [48 * HOUR - 1, "Last read 47 h ago"],
    [48 * HOUR, "Last read 2 days ago"],
    [72 * HOUR, "Last read 3 days ago"],
    [4320 * MIN + 5 * HOUR, "Last read 3 days ago"],
  ])("%i ms after the read says %s", (ms, text) => {
    expect(ago(ms)).toBe(text);
  });

  it("says just now for a clock that runs behind the server", () => {
    expect(lastReadText("2026-11-30T12:03:00.000Z", NOW)).toBe("Last read just now");
  });

  it("says so before any read, or when the time is unreadable", () => {
    expect(lastReadText(null, NOW)).toBe("Not read yet");
    expect(lastReadText("not a date", NOW)).toBe("Not read yet");
  });
});

describe("hasMapGenie", () => {
  it("needs a configured account and at least one game", () => {
    expect(hasMapGenie(response())).toBe(true);
    expect(hasMapGenie(response({ configured: false }))).toBe(false);
    expect(hasMapGenie(response({ games: [] }))).toBe(false);
    expect(hasMapGenie(null)).toBe(false);
  });
});

describe("createMapGenieView: rendering", () => {
  const rendered = (data: MapGenieProgressResponse, storage = memory()) => {
    const view = createMapGenieView(document, { api: { mapgenie: async () => null }, storage });
    view.render(data, NOW);
    return view;
  };

  it("starts hidden, as a panel of its own", () => {
    const { view } = harness();
    expect(view.element.classList.contains("mg")).toBe(true);
    expect(view.element.hidden).toBe(true);
  });

  it("shows each game's title, falling back to its slug", () => {
    const view = rendered(
      response({ games: [game(), game({ game: "sample-saga", title: null, filters: [] })] }),
    );
    expect(texts(view.element, ".mg-title")).toEqual(["Example Quest", "sample-saga"]);
  });

  it("shows when the game was last read", () => {
    const view = rendered(response());
    expect(texts(view.element, ".mg-read")).toEqual(["Last read 6 min ago"]);
    expect(view.element.querySelector(".mg-session")).toBeNull();
  });

  it("says a game has not been read yet", () => {
    const view = rendered(response({ games: [game({ lastReadAt: null })] }));
    expect(texts(view.element, ".mg-read")).toEqual(["Not read yet"]);
  });

  it("adds the finds of an active session", () => {
    const view = rendered(response({ games: [game({ sessionActive: true, sessionFound: 4 })] }));
    expect(texts(view.element, ".mg-session")).toEqual(["+4 this session"]);
  });

  it("shows a session that lost finds with a minus sign, never +-", () => {
    const view = rendered(response({ games: [game({ sessionActive: true, sessionFound: -2 })] }));
    expect(texts(view.element, ".mg-session")).toEqual(["\u22122 this session"]);
  });

  it("shows nothing for an active session with no change", () => {
    const view = rendered(response({ games: [game({ sessionActive: true, sessionFound: 0 })] }));
    expect(view.element.querySelector(".mg-session")).toBeNull();
  });

  it("leaves a finished session's finds out", () => {
    const view = rendered(response({ games: [game({ sessionActive: false, sessionFound: 4 })] }));
    expect(view.element.querySelector(".mg-session")).toBeNull();
  });

  it("groups the rows under their group, with found / total", () => {
    const view = rendered(response(), memory({ [FILTER_SET_STORAGE_KEY]: "all" }));
    expect(texts(view.element, ".mg-group")).toEqual(["Collectibles", "Locations"]);
    const sections = [...view.element.querySelectorAll(".mg-group-rows")];
    expect(sections.map((s) => texts(s, ".mg-name"))).toEqual([
      ["Lanterns", "Old Coins"],
      ["Camps", "Caves"],
    ]);
    expect(texts(view.element, ".mg-count")).toEqual(["3 / 12", "8 / 8", "1 / 5", "0 / 9"]);
  });

  it("keeps one section per group even when its rows are not next to each other", () => {
    const view = rendered(
      response({
        games: [
          game({ filters: [f("A", "one", 0, 1), f("B", "two", 0, 1), f("A", "three", 0, 1)] }),
        ],
      }),
    );
    expect(texts(view.element, ".mg-group")).toEqual(["A", "B"]);
    expect(texts(view.element, ".mg-name")).toEqual(["one", "three", "two"]);
  });

  it("draws a bar as wide as the share found", () => {
    const view = rendered(response(), memory({ [FILTER_SET_STORAGE_KEY]: "all" }));
    const widths = [...view.element.querySelectorAll<HTMLElement>(".mg-fill")].map(
      (e) => e.style.width,
    );
    expect(widths).toEqual(["25%", "100%", "20%", "0%"]);
  });

  it("never draws a bar wider than full, or for an empty total", () => {
    const view = rendered(
      response({ games: [game({ filters: [f("A", "over", 7, 5), f("A", "none", 0, 0)] })] }),
    );
    const widths = [...view.element.querySelectorAll<HTMLElement>(".mg-fill")].map(
      (e) => e.style.width,
    );
    expect(widths).toEqual(["100%", "0%"]);
  });

  it("dims the complete rows only", () => {
    const view = rendered(
      response({
        games: [
          game({
            filters: [
              f("A", "part", 3, 12),
              f("A", "full", 8, 8),
              f("A", "over", 9, 8),
              f("A", "empty", 0, 0),
            ],
          }),
        ],
      }),
    );
    const done = [...view.element.querySelectorAll(".mg-row")].map((r) =>
      r.classList.contains("mg-done"),
    );
    expect(done).toEqual([false, true, true, false]);
  });

  it("says so when a game has no filters at all", () => {
    const view = rendered(response({ games: [game({ filters: [] })] }));
    expect(texts(view.element, ".mg-empty")).toEqual(["No filters read yet"]);
    expect(view.element.querySelector(".mg-row")).toBeNull();
  });

  it.each([
    ["signin", "Map Genie sign-in failed: check the password"],
    ["challenge", "Map Genie asked for a challenge: open mapgenie.io in a browser"],
    ["budget", "Daily Map Genie budget used"],
  ] as const)("shows a fixed notice while blocked by %s", (blocked, text) => {
    const view = rendered(response({ blocked }));
    expect(texts(view.element, ".mg-blocked")).toEqual([text]);
  });

  it("shows no notice when nothing blocks", () => {
    expect(rendered(response()).element.querySelector(".mg-blocked")).toBeNull();
  });

  it("renders names from Map Genie as text, never as markup", () => {
    const view = rendered(
      response({
        games: [
          game({
            title: "<b>Bold</b> Quest",
            filters: [
              f("<i>Group</i>", '<img src=x onerror="alert(1)">', 1, 2, { inPreset: true }),
            ],
          }),
          game({ game: "<u>slug</u>", title: null, filters: [] }),
        ],
      }),
    );
    expect(texts(view.element, ".mg-title")).toEqual(["<b>Bold</b> Quest", "<u>slug</u>"]);
    expect(texts(view.element, ".mg-group")).toEqual(["<i>Group</i>"]);
    expect(texts(view.element, ".mg-name")).toEqual(['<img src=x onerror="alert(1)">']);
    expect(view.element.querySelector("b, i, u, img")).toBeNull();
  });

  it("replaces what it showed on the next render", () => {
    const view = rendered(response());
    view.render(response({ games: [game({ title: "Sample Saga" })] }), NOW);
    expect(texts(view.element, ".mg-title")).toEqual(["Sample Saga"]);
    expect(setButtons(view.element)).toHaveLength(3);
  });

  it("keeps its place when the rows are drawn again", () => {
    const view = rendered(response());
    view.element.scrollTop = 120;
    view.render(response(), NOW + 60_000);
    expect(view.element.scrollTop).toBe(120);
  });
});

describe("createMapGenieView: the filter set", () => {
  it("offers Preset, Tracked and All, with the preset chosen at first", () => {
    const view = createMapGenieView(document, {
      api: { mapgenie: async () => null },
      storage: memory(),
    });
    view.render(response(), NOW);
    expect(texts(view.element, ".mg-set")).toEqual(["Preset", "Tracked", "All"]);
    expect(pressed(view.element)).toEqual(["Preset"]);
    expect(texts(view.element, ".mg-name")).toEqual(["Lanterns", "Old Coins"]);
    expect(view.element.querySelector(".mg-using")).toBeNull();
  });

  it("switches the rows at a tap and stores the choice for this device", () => {
    const storage = memory();
    const view = createMapGenieView(document, { api: { mapgenie: async () => null }, storage });
    view.render(response(), NOW);
    setButtons(view.element)[1]?.click();
    expect(pressed(view.element)).toEqual(["Tracked"]);
    expect(texts(view.element, ".mg-name")).toEqual(["Lanterns", "Old Coins", "Camps"]);
    expect(storage.getItem(FILTER_SET_STORAGE_KEY)).toBe("tracked");
    setButtons(view.element)[2]?.click();
    expect(texts(view.element, ".mg-name")).toHaveLength(4);
    expect(storage.getItem(FILTER_SET_STORAGE_KEY)).toBe("all");
  });

  it("starts from the stored choice", () => {
    const view = createMapGenieView(document, {
      api: { mapgenie: async () => null },
      storage: memory({ [FILTER_SET_STORAGE_KEY]: "all" }),
    });
    view.render(response(), NOW);
    expect(pressed(view.element)).toEqual(["All"]);
    expect(texts(view.element, ".mg-name")).toHaveLength(4);
  });

  it("falls back per game and says which set is in use", () => {
    const view = createMapGenieView(document, {
      api: { mapgenie: async () => null },
      storage: memory(),
    });
    view.render(
      response({
        games: [
          game(),
          game({
            game: "sample-saga",
            title: "Sample Saga",
            filters: [f("A", "tracked one", 0, 1, { tracked: true }), f("A", "other", 0, 1)],
          }),
          game({ game: "pack-one", title: "Pack One", filters: [f("B", "plain", 0, 1)] }),
        ],
      }),
      NOW,
    );
    const sections = [...view.element.querySelectorAll(".mg-game")];
    expect(sections.map((s) => texts(s, ".mg-using"))).toEqual([
      [],
      ["Showing Tracked: no Preset filters"],
      ["Showing All: no Preset filters"],
    ]);
    expect(sections.map((s) => texts(s, ".mg-name"))).toEqual([
      ["Lanterns", "Old Coins"],
      ["tracked one"],
      ["plain"],
    ]);
    // The choice itself stays as it was.
    expect(pressed(view.element)).toEqual(["Preset"]);
  });

  it("names the chosen set in the fallback note", () => {
    const view = createMapGenieView(document, {
      api: { mapgenie: async () => null },
      storage: memory({ [FILTER_SET_STORAGE_KEY]: "tracked" }),
    });
    view.render(response({ games: [game({ filters: [f("B", "plain", 0, 1)] })] }), NOW);
    expect(texts(view.element, ".mg-using")).toEqual(["Showing All: no Tracked filters"]);
  });
});

describe("createMapGenieView: requests", () => {
  it("asks once when the guide changes, and not again for the same guide", async () => {
    const { view, calls } = harness();
    view.setGuide("hub-one");
    view.setGuide("hub-one");
    await flush();
    expect(calls).toEqual(["hub-one"]);
    view.setGuide("hub-two");
    await flush();
    expect(calls).toEqual(["hub-one", "hub-two"]);
  });

  it("asks nothing without a guide", async () => {
    const { view, calls } = harness();
    view.setGuide(null);
    view.setOpen(true);
    view.wake();
    await flush();
    expect(calls).toEqual([]);
  });

  it("is available only for a configured guide with a game, and tells when that changes", async () => {
    let value: MapGenieProgressResponse | null = response();
    const { view, changes } = harness(() => value);
    expect(view.available()).toBe(false);
    view.setGuide("hub-one");
    await flush();
    expect(view.available()).toBe(true);
    expect(changes).toEqual([true]);
    value = response({ games: [] });
    view.setGuide("hub-two");
    // Hidden at once: the answer for the new guide is not in yet.
    expect(view.available()).toBe(false);
    await flush();
    expect(changes).toEqual([true, false]);
    value = response({ configured: false });
    view.setGuide("hub-three");
    await flush();
    value = null;
    view.setGuide("hub-four");
    await flush();
    expect(view.available()).toBe(false);
    expect(changes).toEqual([true, false]);
  });

  it("stays unavailable when the request fails", async () => {
    const { view, changes } = harness(() => {
      throw new Error("down");
    });
    view.setGuide("hub-one");
    await flush();
    expect(view.available()).toBe(false);
    expect(changes).toEqual([]);
  });

  it("drops an answer for a guide that is no longer the open one", async () => {
    const waiting: ((v: MapGenieProgressResponse) => void)[] = [];
    const view = createMapGenieView(document, {
      api: { mapgenie: () => new Promise((resolve) => waiting.push(resolve)) },
      storage: memory(),
    });
    view.setGuide("hub-one");
    view.setGuide("hub-two");
    waiting[1]?.(response({ games: [game({ title: "Second" })] }));
    await flush();
    waiting[0]?.(response({ games: [game({ title: "First" })] }));
    await flush();
    expect(texts(view.element, ".mg-title")).toEqual(["Second"]);
  });

  it("asks again on wake, closed, while the guide has had no answer", async () => {
    let fail = true;
    const { view, calls, changes } = harness(() => {
      if (fail) throw new Error("down");
      return response();
    });
    view.setGuide("hub-one");
    await flush();
    expect(view.available()).toBe(false);
    view.wake();
    await flush();
    expect(calls).toHaveLength(2);
    expect(view.available()).toBe(false);
    fail = false;
    view.wake();
    await flush();
    expect(calls).toHaveLength(3);
    expect(view.available()).toBe(true);
    expect(changes).toEqual([true]);
    // Answered now: a later wake asks nothing while closed.
    view.wake();
    view.resume();
    await flush();
    expect(calls).toHaveLength(3);
  });

  it("an unanswered guide is not asked about on wake in the background", async () => {
    const { view, calls } = harness(() => {
      throw new Error("down");
    });
    view.setGuide("hub-one");
    await flush();
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    view.wake();
    await flush();
    expect(calls).toHaveLength(1);
  });

  it("asks on resume for a guide that changed while paused", async () => {
    let paused = true;
    const { view, calls, changes } = harness(() => response(), { paused: () => paused });
    view.setGuide("hub-one");
    await flush();
    expect(calls).toEqual([]);
    paused = false;
    view.resume();
    await flush();
    expect(calls).toEqual(["hub-one"]);
    expect(view.available()).toBe(true);
    expect(changes).toEqual([true]);
  });

  it("counts an unknown guide and a guide without Map Genie as answered", async () => {
    let value: MapGenieProgressResponse | null = null;
    const { view, calls } = harness(() => value);
    view.setGuide("hub-one");
    await flush();
    view.wake();
    view.resume();
    await flush();
    expect(calls).toEqual(["hub-one"]);
    value = response({ configured: false, games: [] });
    view.setGuide("hub-two");
    await flush();
    view.wake();
    view.resume();
    await flush();
    expect(calls).toEqual(["hub-one", "hub-two"]);
  });

  it("a new guide starts unanswered, whatever the last one was", async () => {
    let fail = false;
    const { view, calls } = harness(() => {
      if (fail) throw new Error("down");
      return response();
    });
    view.setGuide("hub-one");
    await flush();
    fail = true;
    view.setGuide("hub-two");
    await flush();
    fail = false;
    view.wake();
    await flush();
    expect(calls).toEqual(["hub-one", "hub-two", "hub-two"]);
    expect(view.available()).toBe(true);
  });

  it("reads at once on resume while open", async () => {
    let paused = false;
    const { view, calls } = harness(() => response(), { paused: () => paused });
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    await flush();
    paused = true;
    view.resume();
    await flush();
    expect(calls).toHaveLength(2);
    paused = false;
    view.resume();
    await flush();
    expect(calls).toHaveLength(3);
  });

  it("polls nothing while closed", async () => {
    const { view, calls, timers } = harness();
    view.setGuide("hub-one");
    await flush();
    expect(timers).toHaveLength(0);
    view.wake();
    await flush();
    expect(calls).toEqual(["hub-one"]);
  });

  it("asks at once when opened, then every 60 seconds", async () => {
    const { view, calls, running } = harness();
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    expect(view.element.hidden).toBe(false);
    await flush();
    expect(calls).toHaveLength(2);
    expect(running().map((t) => t.ms)).toEqual([MAPGENIE_REFRESH_MS]);
    expect(MAPGENIE_REFRESH_MS).toBe(60_000);
    running()[0]?.fn();
    running()[0]?.fn();
    await flush();
    expect(calls).toHaveLength(4);
  });

  it("opening twice starts one timer and asks once", async () => {
    const { view, calls, timers } = harness();
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    view.setOpen(true);
    await flush();
    expect(timers).toHaveLength(1);
    expect(calls).toHaveLength(2);
  });

  it("stops the timer when closed; a late firing asks nothing", async () => {
    const { view, calls, timers, running } = harness();
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    await flush();
    view.setOpen(false);
    expect(view.element.hidden).toBe(true);
    expect(running()).toHaveLength(0);
    timers[0]?.fn();
    await flush();
    expect(calls).toHaveLength(2);
  });

  it("asks again on wake while open", async () => {
    const { view, calls } = harness();
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    await flush();
    view.wake();
    await flush();
    expect(calls).toHaveLength(3);
  });

  it("skips the 60-second read while the page is in the background", async () => {
    const { view, calls, running } = harness();
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    await flush();
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    running()[0]?.fn();
    await flush();
    expect(calls).toHaveLength(2);
  });

  it("asks nothing while paused", async () => {
    let paused = true;
    const { view, calls, running } = harness(() => response(), { paused: () => paused });
    view.setGuide("hub-one");
    view.setOpen(true);
    running()[0]?.fn();
    view.wake();
    await flush();
    expect(calls).toEqual([]);
    paused = false;
    view.wake();
    await flush();
    expect(calls).toEqual(["hub-one"]);
  });

  it("draws what the server answers, with the time of the answer", async () => {
    let at = NOW;
    const { view, running } = harness(() => response(), { now: () => at });
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    await flush();
    expect(texts(view.element, ".mg-read")).toEqual(["Last read 6 min ago"]);
    at = NOW + 60_000;
    running()[0]?.fn();
    await flush();
    expect(texts(view.element, ".mg-read")).toEqual(["Last read 7 min ago"]);
  });

  it("keeps the last answer when a refresh fails, and its age still moves on", async () => {
    let at = NOW;
    let fail = false;
    const { view, running } = harness(
      () => {
        if (fail) throw new Error("down");
        return response();
      },
      { now: () => at },
    );
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    await flush();
    fail = true;
    at = NOW + 120_000;
    running()[0]?.fn();
    await flush();
    expect(view.available()).toBe(true);
    expect(texts(view.element, ".mg-title")).toEqual(["Example Quest"]);
    expect(texts(view.element, ".mg-read")).toEqual(["Last read 8 min ago"]);
  });

  it("keeps the button and its values when a refresh answers 503, and wakes still ask", async () => {
    let unavailable = false;
    const { view, calls, changes, running } = harness(() => {
      if (unavailable) throw new ApiError(503);
      return response();
    });
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    await flush();
    unavailable = true;
    running()[0]?.fn();
    await flush();
    expect(view.available()).toBe(true);
    expect(changes).toEqual([true]);
    expect(texts(view.element, ".mg-title")).toEqual(["Example Quest"]);
    expect(texts(view.element, ".mg-count")).toEqual(["3 / 12", "8 / 8"]);
    view.wake();
    await flush();
    expect(view.available()).toBe(true);
    expect(calls).toHaveLength(4);
  });

  it("takes a 503 for a guide's first read as no answer, and asks again on wake", async () => {
    let unavailable = true;
    const { view, calls } = harness(() => {
      if (unavailable) throw new ApiError(503);
      return response();
    });
    view.setGuide("hub-one");
    await flush();
    expect(view.available()).toBe(false);
    unavailable = false;
    view.wake();
    await flush();
    expect(calls).toHaveLength(2);
    expect(view.available()).toBe(true);
  });

  it("becomes unavailable when a refresh finds no game any more", async () => {
    let value = response();
    const { view, changes, running } = harness(() => value);
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    await flush();
    value = response({ games: [] });
    running()[0]?.fn();
    await flush();
    expect(view.available()).toBe(false);
    expect(changes).toEqual([true, false]);
    expect(view.element.querySelector(".mg-game")).toBeNull();
  });

  it("puts the panel back where it was scrolled to when shown again", async () => {
    const { view } = harness();
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    view.element.scrollTop = 90;
    view.setOpen(false);
    view.element.scrollTop = 0;
    view.setOpen(true);
    expect(view.element.scrollTop).toBe(90);
  });

  it("starts a new guide's panel at the top", async () => {
    const { view } = harness();
    view.setGuide("hub-one");
    await flush();
    view.setOpen(true);
    view.element.scrollTop = 90;
    view.setOpen(false);
    view.setGuide("hub-two");
    await flush();
    view.setOpen(true);
    expect(view.element.scrollTop).toBe(0);
  });
});
