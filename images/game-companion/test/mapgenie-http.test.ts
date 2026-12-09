import { mkdir, mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import {
  BASE_URL,
  MapGenieBlocked,
  MapGenieHttp,
  MapGenieHttpError,
  DEFAULT_USER_AGENT,
  isAllowed,
  type BlockReason,
  type RequestKind,
  type RequestResult,
} from "../src/server/mapgenie-http.js";

const T0 = Date.UTC(2026, 10, 5, 12, 0, 0);
const DAY = 86_400_000;
const PAGE = "/example-quest/maps/town";
const CHALLENGE_HTML = "<html><head><title>Just a moment...</title></head></html>";

type Reply = { status: number; text?: string; headers?: Record<string, string> } | Error;

let root: string;
let stateDir: string;

beforeEach(async () => {
  root = await mkdtemp(join(tmpdir(), "mapgenie-http-"));
  stateDir = join(root, "mapgenie");
});

afterEach(async () => {
  await rm(root, { recursive: true, force: true });
});

interface Rig {
  http: MapGenieHttp;
  clock: { t: number };
  fetchFn: Mock<typeof fetch>;
  sleeps: number[];
  log: ReturnType<typeof vi.fn>;
  replies: Reply[];
  /** A second instance on the same state directory and clock: a restart. */
  restart: () => Promise<Rig>;
  /** Set to run something while a request is in its pacing wait. */
  hooks: { onSleep?: () => void };
}

async function rig(dailyBudget = 400, clock = { t: T0 }, userAgent?: string): Promise<Rig> {
  const replies: Reply[] = [];
  const sleeps: number[] = [];
  const fetchFn = vi.fn<typeof fetch>(() => {
    const next = replies.shift() ?? { status: 200, text: "ok" };
    if (next instanceof Error) return Promise.reject(next);
    return Promise.resolve(
      new Response(
        next.text ?? "",
        next.headers ? { status: next.status, headers: next.headers } : { status: next.status },
      ),
    );
  });
  const log = vi.fn();
  const hooks: Rig["hooks"] = {};
  const http = new MapGenieHttp({
    stateDir,
    dailyBudget,
    fetch: fetchFn,
    now: () => clock.t,
    sleep: (ms) => {
      sleeps.push(ms);
      clock.t += ms;
      hooks.onSleep?.();
      return Promise.resolve();
    },
    log,
    ...(userAgent === undefined ? {} : { userAgent }),
  });
  await http.load();
  return {
    http,
    clock,
    fetchFn,
    sleeps,
    log,
    replies,
    hooks,
    restart: () => rig(dailyBudget, clock),
  };
}

async function blockedReason(p: Promise<unknown>): Promise<BlockReason | "none"> {
  try {
    await p;
  } catch (err) {
    if (err instanceof MapGenieBlocked) return err.reason;
    throw err;
  }
  return "none";
}

async function httpStatus(p: Promise<unknown>): Promise<number | null | "none"> {
  try {
    await p;
  } catch (err) {
    if (err instanceof MapGenieHttpError) return err.status;
    throw err;
  }
  return "none";
}

const count = (http: MapGenieHttp, kind: RequestKind, result: RequestResult): number =>
  http.counters().find((c) => c.kind === kind && c.result === result)?.value ?? -1;

describe("MapGenieHttp", () => {
  it("refuses every path outside the allowlist without fetching", async () => {
    const r = await rig();
    const refused: [string, string][] = [
      ["GET", "/api/v1/user/locations"],
      ["POST", "/api/v1/user/locations"],
      ["DELETE", "/login"],
      ["GET", "/example-quest"],
      ["GET", "/api/v1/maps/12/data/../x"],
      ["PUT", "/sitemap.xml"],
      ["POST", "/api/v1/user/map-data/12"],
      ["GET", "/api/v1/user/locations/12"],
      ["GET", "/api/v1/maps/12/data?x=1"],
      ["GET", "/example-quest/maps/town/"],
      ["GET", "/Example-Quest/maps/town"],
      ["GET", "/example-quest/maps/town\n"],
      ["GET", "//evil.example.invalid/maps/town"],
      ["GET", "@evil.example.invalid/maps/town"],
      ["GET", ".evil.example.invalid/maps/town"],
      ["get", "/login"],
      ["GET", ""],
    ];
    for (const [method, path] of refused) {
      expect(isAllowed(method, path), `${method} ${path}`).toBe(false);
      expect(await blockedReason(r.http.request(method as "GET", path, "page"))).toBe("forbidden");
    }
    expect(r.fetchFn).toHaveBeenCalledTimes(0);
    expect(r.http.remaining()).toBe(400);

    expect(isAllowed("GET", "/example-quest/maps/town")).toBe(true);
    expect(isAllowed("GET", "/sitemap.xml")).toBe(true);
    expect(isAllowed("GET", "/api/v1/maps/12/data")).toBe(true);
    expect(isAllowed("GET", "/api/v1/user/map-data/12")).toBe(true);
    expect(isAllowed("GET", "/login")).toBe(true);
    expect(isAllowed("POST", "/login")).toBe(true);
  });

  it("sends the request to mapgenie.io with the user agent, headers and body", async () => {
    const r = await rig();
    r.replies.push({ status: 200, text: "hello", headers: { "x-test": "1" } });
    const reply = await r.http.request("POST", "/login", "login", {
      headers: { Cookie: "made_up=1" },
      body: "a=b",
    });
    expect(reply.status).toBe(200);
    expect(reply.text).toBe("hello");
    expect(reply.headers.get("x-test")).toBe("1");
    const [url, init] = r.fetchFn.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`${BASE_URL}/login`);
    expect(BASE_URL).toBe("https://mapgenie.io");
    expect(init.method).toBe("POST");
    expect(init.body).toBe("a=b");
    expect(init.headers).toEqual({ "User-Agent": DEFAULT_USER_AGENT, Cookie: "made_up=1" });
    expect(init.signal).toBeInstanceOf(AbortSignal);
  });

  it("says what it is: no browser user agent, since Fastly challenges a browser's name on a non-browser connection", async () => {
    expect(DEFAULT_USER_AGENT).toBe(
      "game-companion (self-hosted; reads its owner's Map Genie progress)",
    );
    expect(DEFAULT_USER_AGENT).not.toMatch(/Mozilla|Chrome|Safari|Firefox|Gecko/);
    const r = await rig(400, { t: T0 }, "game-companion/9.9.9 (test)");
    await r.http.request("GET", "/login", "login");
    const [, init] = r.fetchFn.mock.calls[0] as [string, RequestInit];
    expect(init.headers).toEqual({ "User-Agent": "game-companion/9.9.9 (test)" });
  });

  it("spaces requests at least 2 s apart", async () => {
    const r = await rig();
    let release: (v: Response) => void = () => undefined;
    r.fetchFn.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );
    const first = r.http.request("GET", PAGE, "page");
    const second = r.http.request("GET", "/example-quest/maps/cave", "page");
    await vi.waitFor(() => expect(r.fetchFn).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 30));
    // The second waits for the first to end before it even starts its wait.
    expect(r.fetchFn).toHaveBeenCalledTimes(1);
    expect(r.sleeps).toEqual([]);
    release(new Response("one"));
    expect((await first).text).toBe("one");
    await second;
    expect(r.fetchFn).toHaveBeenCalledTimes(2);
    expect(r.sleeps).toEqual([2000]);

    // Only the rest of the gap is waited for, and nothing once it has passed.
    r.clock.t += 500;
    await r.http.request("GET", PAGE, "page");
    expect(r.sleeps).toEqual([2000, 1500]);
    r.clock.t += 2000;
    await r.http.request("GET", PAGE, "page");
    expect(r.sleeps).toEqual([2000, 1500]);
  });

  it("keeps the queue going after a failed request", async () => {
    const r = await rig();
    r.replies.push(new Error("boom"));
    const first = httpStatus(r.http.request("GET", PAGE, "page"));
    const second = r.http.request("GET", PAGE, "page");
    expect(await first).toBeNull();
    expect((await second).status).toBe(200);
    expect(r.sleeps).toEqual([2000]);
  });

  it("stops at the daily budget until the next UTC day", async () => {
    const r = await rig(2, { t: Date.UTC(2026, 10, 5, 23, 0, 0) });
    expect(r.http.remaining()).toBe(2);
    expect(r.http.budgetExhausted()).toBe(false);
    await r.http.request("GET", PAGE, "page");
    expect(r.http.remaining()).toBe(1);
    await r.http.request("GET", PAGE, "page");
    expect(r.http.remaining()).toBe(0);
    expect(r.http.budgetExhausted()).toBe(true);
    expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("budget");
    expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("budget");
    expect(r.fetchFn).toHaveBeenCalledTimes(2);
    expect(r.log.mock.calls.filter((c) => c[0] === "mapgenie budget exhausted")).toHaveLength(1);

    r.clock.t = Date.UTC(2026, 10, 6, 0, 0, 1);
    expect(r.http.budgetExhausted()).toBe(false);
    expect(r.http.remaining()).toBe(2);
    await r.http.request("GET", PAGE, "page");
    expect(r.fetchFn).toHaveBeenCalledTimes(3);
    expect(r.http.remaining()).toBe(1);

    // A failed request still spends budget, and the next day's exhaustion is logged again.
    r.replies.push(new Error("down"));
    expect(await httpStatus(r.http.request("GET", PAGE, "page"))).toBeNull();
    expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("budget");
    expect(r.log.mock.calls.filter((c) => c[0] === "mapgenie budget exhausted")).toHaveLength(2);
  });

  it("keeps the day's count across a restart", async () => {
    const r = await rig(3);
    await r.http.request("GET", PAGE, "page");
    await r.http.request("GET", PAGE, "page");
    const again = await r.restart();
    expect(again.http.remaining()).toBe(1);
    await again.http.request("GET", PAGE, "page");
    expect(await blockedReason(again.http.request("GET", PAGE, "page"))).toBe("budget");
    expect(again.fetchFn).toHaveBeenCalledTimes(1);

    const state = JSON.parse(await readFile(join(stateDir, "state.json"), "utf8")) as unknown;
    expect(state).toEqual({
      day: "2026-11-05",
      count: 3,
      challengeUntil: 0,
      backoffUntil: 0,
      backoffMs: 0,
    });

    // The next day a stored count is stale.
    again.clock.t += DAY;
    const tomorrow = await again.restart();
    expect(tomorrow.http.remaining()).toBe(3);
  });

  it("backs off on 429 and 5xx, doubling to 30 min", async () => {
    const r = await rig();
    r.replies.push({ status: 429 });
    expect(await httpStatus(r.http.request("GET", PAGE, "page"))).toBe(429);
    expect(r.log).toHaveBeenCalledWith("mapgenie backoff", { ms: 60_000 });
    r.clock.t += 59_000;
    expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("backoff");
    expect(r.fetchFn).toHaveBeenCalledTimes(1);
    r.clock.t += 1000;

    const waits: number[] = [];
    for (let i = 0; i < 8; i++) {
      r.replies.push({ status: i % 2 === 0 ? 503 : 500 });
      const at = r.clock.t;
      expect(await httpStatus(r.http.request("GET", PAGE, "page"))).toBeGreaterThanOrEqual(500);
      // The block lasts exactly as long as the logged wait.
      const ms = (r.log.mock.calls.at(-1) as [string, { ms: number }])[1].ms;
      waits.push(ms);
      r.clock.t = at + ms - 1;
      expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("backoff");
      r.clock.t = at + ms;
    }
    expect(waits).toEqual([
      120_000, 240_000, 480_000, 960_000, 1_800_000, 1_800_000, 1_800_000, 1_800_000,
    ]);

    // The backoff survives a restart.
    r.replies.push({ status: 502 });
    await httpStatus(r.http.request("GET", PAGE, "page"));
    const again = await r.restart();
    expect(await blockedReason(again.http.request("GET", PAGE, "page"))).toBe("backoff");
    expect(again.fetchFn).toHaveBeenCalledTimes(0);
    again.clock.t += 1_800_000;

    // A 200 resets it: the next failure starts from 60 s again, also after a restart.
    await again.http.request("GET", PAGE, "page");
    const third = await again.restart();
    third.clock.t += 2000;
    third.replies.push({ status: 429 });
    await httpStatus(third.http.request("GET", PAGE, "page"));
    expect(third.log).toHaveBeenLastCalledWith("mapgenie backoff", { ms: 60_000 });
  });

  it("blocks for a day on a challenge page", async () => {
    for (const status of [403, 503]) {
      await rm(stateDir, { recursive: true, force: true });
      const r = await rig();
      r.replies.push({ status, text: CHALLENGE_HTML });
      expect(r.http.challengeBlocked()).toBe(false);
      expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("challenge");
      expect(r.http.challengeBlocked()).toBe(true);
      expect(r.log).toHaveBeenCalledWith("mapgenie challenge block");
      expect(r.log.mock.calls.some((c) => c[0] === "mapgenie backoff")).toBe(false);
      expect(count(r.http, "page", "error")).toBe(1);
      expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("challenge");
      expect(r.fetchFn).toHaveBeenCalledTimes(1);

      const at = r.clock.t;
      r.clock.t = at + DAY - 1;
      const again = await r.restart();
      expect(again.http.challengeBlocked()).toBe(true);
      expect(await blockedReason(again.http.request("GET", PAGE, "page"))).toBe("challenge");
      expect(again.fetchFn).toHaveBeenCalledTimes(0);
      again.clock.t = at + DAY;
      expect(again.http.challengeBlocked()).toBe(false);
      expect((await again.http.request("GET", PAGE, "page")).status).toBe(200);
      r.clock.t = T0;
    }
  });

  it("stopForChallenge blocks for a day and is saved", async () => {
    const r = await rig();
    r.http.stopForChallenge();
    expect(r.http.challengeBlocked()).toBe(true);
    await r.http.settled();
    const again = await r.restart();
    expect(again.http.challengeBlocked()).toBe(true);
    expect(await blockedReason(again.http.request("GET", "/login", "login"))).toBe("challenge");
  });

  it("a 503 without challenge text backs off", async () => {
    const r = await rig();
    r.replies.push({ status: 503, text: "Service Unavailable" });
    expect(await httpStatus(r.http.request("GET", PAGE, "page"))).toBe(503);
    expect(r.http.challengeBlocked()).toBe(false);
    expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("backoff");
  });

  it("returns a 403 without challenge text, and challenge text on a 200", async () => {
    const r = await rig();
    r.replies.push({ status: 403, text: "Forbidden" }, { status: 200, text: CHALLENGE_HTML });
    expect((await r.http.request("GET", PAGE, "page")).status).toBe(403);
    expect((await r.http.request("GET", PAGE, "page")).status).toBe(200);
    expect(r.http.challengeBlocked()).toBe(false);
  });

  it("does not follow redirects", async () => {
    const r = await rig();
    r.replies.push({ status: 302, headers: { location: "/login" } });
    const reply = await r.http.request("GET", PAGE, "page");
    expect(reply.status).toBe(302);
    expect(reply.headers.get("location")).toBe("/login");
    expect((r.fetchFn.mock.calls[0] as [string, RequestInit])[1].redirect).toBe("manual");
    expect(count(r.http, "page", "error")).toBe(1);
  });

  it("counts results", async () => {
    const r = await rig();
    const zero = r.http.counters();
    expect(zero.map((c) => `${c.kind}/${c.result}`)).toEqual([
      "page/ok",
      "page/error",
      "page/rejected",
      "map_data/ok",
      "map_data/error",
      "map_data/rejected",
      "user/ok",
      "user/error",
      "user/rejected",
      "login/ok",
      "login/error",
      "login/rejected",
    ]);
    expect(zero.every((c) => c.value === 0)).toBe(true);

    r.replies.push({ status: 200 }, { status: 404 }, new Error("down"), { status: 200 });
    await r.http.request("GET", PAGE, "page");
    await r.http.request("GET", "/api/v1/maps/12/data", "map_data");
    expect(await httpStatus(r.http.request("GET", "/api/v1/user/map-data/12", "user"))).toBeNull();
    await r.http.request("GET", "/api/v1/user/map-data/12", "user");
    // A sign-in reply of any status is the account's to count.
    r.replies.push({ status: 302 }, { status: 419 });
    await r.http.request("POST", "/login", "login");
    await r.http.request("POST", "/login", "login");

    r.http.record("login", "rejected");
    r.http.record("login", "rejected");
    r.http.record("user", "ok");

    const got = Object.fromEntries(
      r.http.counters().map((c) => [`${c.kind}/${c.result}`, c.value]),
    );
    expect(got).toEqual({
      "page/ok": 1,
      "page/error": 0,
      "page/rejected": 0,
      "map_data/ok": 0,
      "map_data/error": 1,
      "map_data/rejected": 0,
      "user/ok": 1,
      "user/error": 1,
      "user/rejected": 0,
      "login/ok": 0,
      "login/error": 0,
      "login/rejected": 2,
    });

    // The error cases `request` throws on are counted for user and login too.
    r.clock.t += 2000;
    r.replies.push({ status: 500 });
    expect(await httpStatus(r.http.request("POST", "/login", "login"))).toBe(500);
    expect(count(r.http, "login", "error")).toBe(1);
    r.clock.t += 60_000;
    r.replies.push({ status: 403, text: CHALLENGE_HTML });
    expect(await blockedReason(r.http.request("GET", "/login", "login"))).toBe("challenge");
    expect(count(r.http, "login", "error")).toBe(2);
    // A refusal before any request is not counted.
    expect(await blockedReason(r.http.request("GET", "/login", "login"))).toBe("challenge");
    expect(count(r.http, "login", "error")).toBe(2);
  });

  it("state.json is mode 0600 in a 0700 directory", async () => {
    const r = await rig();
    await r.http.request("GET", PAGE, "page");
    expect((await stat(stateDir)).mode & 0o777).toBe(0o700);
    expect((await stat(join(stateDir, "state.json"))).mode & 0o777).toBe(0o600);
    // Written by rename: no temp file is left behind.
    expect(await readdir(stateDir)).toEqual(["state.json"]);
  });

  it("makes no request while the state cannot be saved", async () => {
    // A state directory under a plain file can never be created.
    const blocker = join(root, "blocker");
    stateDir = join(blocker, "mapgenie");
    const r = await rig(5);
    await writeFile(blocker, "");
    expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("state");
    expect(await blockedReason(r.http.request("GET", "/login", "login"))).toBe("state");
    expect(r.fetchFn).toHaveBeenCalledTimes(0);
    expect(r.http.remaining()).toBe(5);
    expect(r.http.counters().every((c) => c.value === 0)).toBe(true);
    const failures = (): number =>
      r.log.mock.calls.filter((c) => c[0] === "mapgenie state write failed").length;
    expect(failures()).toBe(1);

    // Once it can be written, requests go out again; a later failure is said again.
    await rm(blocker);
    expect((await r.http.request("GET", PAGE, "page")).status).toBe(200);
    expect(r.http.remaining()).toBe(4);
    await rm(blocker, { recursive: true });
    await writeFile(blocker, "");
    expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("state");
    expect(r.fetchFn).toHaveBeenCalledTimes(1);
    expect(failures()).toBe(2);
  });

  it("does not send a queued request after a challenge block set during its wait", async () => {
    const r = await rig();
    await r.http.request("GET", PAGE, "page");
    r.hooks.onSleep = () => r.http.stopForChallenge();
    expect(await blockedReason(r.http.request("GET", PAGE, "page"))).toBe("challenge");
    expect(r.sleeps).toEqual([2000]);
    expect(r.fetchFn).toHaveBeenCalledTimes(1);
    expect(r.http.remaining()).toBe(399);
  });

  it("treats the budget as spent when the state file is damaged", async () => {
    const UNUSABLE = "mapgenie state file unusable; budget treated as spent";
    const r = await rig(5);
    await r.http.request("GET", PAGE, "page");
    const file = join(stateDir, "state.json");

    for (const text of ["{not json", "[1, 2]", "null", '"text"']) {
      await writeFile(file, text);
      const broken = await r.restart();
      expect(broken.http.remaining(), text).toBe(0);
      expect(broken.http.budgetExhausted()).toBe(true);
      expect(await blockedReason(broken.http.request("GET", PAGE, "page"))).toBe("budget");
      expect(broken.fetchFn).toHaveBeenCalledTimes(0);
      expect(broken.log).toHaveBeenCalledWith(UNUSABLE);
      // Nothing was written over it, and the next UTC day starts again.
      expect(await readFile(file, "utf8")).toBe(text);
      broken.clock.t += DAY;
      expect(broken.http.remaining()).toBe(5);
      broken.clock.t -= DAY;
    }

    // A file that is there but cannot be read (here: a directory) is not a fresh start either.
    await rm(file);
    await mkdir(file);
    const unreadable = await r.restart();
    expect(unreadable.http.remaining()).toBe(0);
    expect(unreadable.log).toHaveBeenCalledWith(UNUSABLE);
    await rm(file, { recursive: true });

    // No file at all is a fresh start, and says nothing.
    const fresh = await r.restart();
    expect(fresh.http.remaining()).toBe(5);
    expect(fresh.log).not.toHaveBeenCalled();
  });

  it("reads a damaged field as its most restrictive value", async () => {
    const r = await rig(5);
    await r.http.request("GET", PAGE, "page");
    const file = join(stateDir, "state.json");
    const good = { day: "2026-11-05", count: 1, challengeUntil: 0, backoffUntil: 0, backoffMs: 0 };
    const load = async (state: Record<string, unknown>): Promise<Rig> => {
      await writeFile(file, JSON.stringify(state));
      return r.restart();
    };

    expect((await load(good)).http.remaining()).toBe(4);

    const without = (key: string): Record<string, unknown> =>
      Object.fromEntries(Object.entries(good).filter(([k]) => k !== key));
    const badCounts: Record<string, unknown>[] = [
      { ...good, count: -4 },
      { ...good, count: "12" },
      { ...good, count: 1.5 },
      { ...good, count: null },
      without("count"),
      { ...good, day: 20261105 },
      { ...good, day: "today" },
    ];
    for (const state of badCounts) {
      const odd = await load(state);
      expect(odd.http.remaining(), JSON.stringify(state)).toBe(0);
      expect(await blockedReason(odd.http.request("GET", PAGE, "page"))).toBe("budget");
      expect(odd.fetchFn).toHaveBeenCalledTimes(0);
      expect(odd.http.challengeBlocked()).toBe(false);
    }
    // A count above the budget is no more than a spent budget.
    expect((await load({ ...good, count: 9000 })).http.remaining()).toBe(0);

    const badChallenges: Record<string, unknown>[] = [
      { ...good, challengeUntil: "soon" },
      { ...good, challengeUntil: -1 },
      { ...good, challengeUntil: null },
      without("challengeUntil"),
      // Valid, but further off than any block lasts: cut to 24 h.
      { ...good, challengeUntil: T0 + 900 * DAY },
    ];
    for (const state of badChallenges) {
      const odd = await load(state);
      expect(odd.http.challengeBlocked(), JSON.stringify(state)).toBe(true);
      expect(await blockedReason(odd.http.request("GET", PAGE, "page"))).toBe("challenge");
      odd.clock.t += DAY - 1;
      expect(odd.http.challengeBlocked()).toBe(true);
      odd.clock.t += 1;
      expect(odd.http.challengeBlocked()).toBe(false);
      odd.clock.t -= DAY;
    }

    // A damaged backoff time blocks for the 30 min cap, and a damaged length starts at the cap.
    const backoff = await load({ ...good, backoffUntil: "soon", backoffMs: "long" });
    expect(await blockedReason(backoff.http.request("GET", PAGE, "page"))).toBe("backoff");
    backoff.clock.t += 1_800_000 - 1;
    expect(await blockedReason(backoff.http.request("GET", PAGE, "page"))).toBe("backoff");
    backoff.clock.t += 1;
    backoff.replies.push({ status: 503 });
    expect(await httpStatus(backoff.http.request("GET", PAGE, "page"))).toBe(503);
    expect(backoff.log).toHaveBeenLastCalledWith("mapgenie backoff", { ms: 1_800_000 });
    expect(backoff.fetchFn).toHaveBeenCalledTimes(1);
  });

  it("keeps secrets out of errors and logs", async () => {
    const r = await rig();
    const secret = "made-up-session-value";
    r.replies.push(new TypeError(`Invalid header value: "Cookie: s=${secret}"`));
    let caught: unknown;
    try {
      await r.http.request("GET", "/api/v1/user/map-data/12", "user", {
        headers: { Cookie: `s=${secret}` },
      });
    } catch (err) {
      caught = err;
    }
    expect(caught).toBeInstanceOf(MapGenieHttpError);
    const err = caught as MapGenieHttpError;
    expect(err.status).toBeNull();
    expect(err.message).toBe("Map Genie request failed");
    expect(err.cause).toBeUndefined();
    expect(JSON.stringify(r.log.mock.calls)).not.toContain(secret);
    expect(new MapGenieBlocked("budget").message).toBe("Map Genie reads are blocked");
    expect(new MapGenieHttpError(503).message).toBe("Map Genie request failed");
  });

  it("gives up on a reply that never arrives", async () => {
    const r = await rig();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      r.fetchFn.mockImplementationOnce(
        (_url, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
          }),
      );
      const pending = httpStatus(r.http.request("GET", PAGE, "page"));
      while (r.fetchFn.mock.calls.length === 0) await new Promise((res) => setImmediate(res));
      await vi.advanceTimersByTimeAsync(24_999);
      expect(r.http.counters()[1]?.value).toBe(0);
      await vi.advanceTimersByTimeAsync(1);
      expect(await pending).toBeNull();
      expect(count(r.http, "page", "error")).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("MapGenieHttp.probe", () => {
  it("asks for the sign-in form with no cookie, even while a challenge block holds", async () => {
    const r = await rig();
    r.http.stopForChallenge();
    r.replies.push({ status: 200, text: "<form>" });
    const reply = await r.http.probe();
    expect(reply.status).toBe(200);
    expect(reply.text).toBe("<form>");
    const [url, init] = r.fetchFn.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`${BASE_URL}/login`);
    expect(init.method).toBe("GET");
    expect(init.headers).toEqual({ "User-Agent": DEFAULT_USER_AGENT, Accept: "text/html" });
    // It only looks: the block is still there, and the request was spent from the budget.
    expect(r.http.challengeBlocked()).toBe(true);
    expect(r.http.remaining()).toBe(399);
  });

  it("hands back a challenge reply without starting a block", async () => {
    const r = await rig();
    r.replies.push({ status: 403, text: CHALLENGE_HTML });
    expect((await r.http.probe()).status).toBe(403);
    expect(r.http.challengeBlocked()).toBe(false);
    expect(r.log).not.toHaveBeenCalledWith("mapgenie challenge block");
  });

  it("keeps to the budget, the backoff and the spacing", async () => {
    const spent = await rig(1);
    await spent.http.request("GET", PAGE, "page");
    expect(await blockedReason(spent.http.probe())).toBe("budget");
    expect(spent.fetchFn).toHaveBeenCalledTimes(1);

    // Each rig below starts from an empty state directory: they would share it otherwise.
    await rm(stateDir, { recursive: true, force: true });
    const r = await rig();
    r.replies.push({ status: 503, text: "busy" });
    expect(await httpStatus(r.http.request("GET", PAGE, "page"))).toBe(503);
    expect(await blockedReason(r.http.probe())).toBe("backoff");

    await rm(stateDir, { recursive: true, force: true });
    const paced = await rig();
    await paced.http.request("GET", PAGE, "page");
    await paced.http.probe();
    expect(paced.sleeps).toEqual([2000]);
  });

  it("fails with no status when nothing arrives", async () => {
    const r = await rig();
    r.replies.push(new Error("offline"));
    expect(await httpStatus(r.http.probe())).toBeNull();
  });
});
