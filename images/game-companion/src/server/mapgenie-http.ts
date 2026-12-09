import { chmod, mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { CHALLENGE } from "./mapgenie-parse.js";

export type RequestKind = "page" | "map_data" | "user" | "login";
export type RequestResult = "ok" | "error" | "rejected";
export type BlockReason = "forbidden" | "budget" | "backoff" | "challenge" | "state";

/** Thrown before any request is made: reads are blocked, for the reason given. */
export class MapGenieBlocked extends Error {
  constructor(readonly reason: BlockReason) {
    super("Map Genie reads are blocked");
    this.name = "MapGenieBlocked";
  }
}

/** A request that failed: `status` is the reply's, or null when none arrived (network, timeout). */
export class MapGenieHttpError extends Error {
  constructor(readonly status: number | null) {
    super("Map Genie request failed");
    this.name = "MapGenieHttpError";
  }
}

export interface HttpReply {
  status: number;
  headers: Headers;
  text: string;
}

export interface MapGenieHttpOptions {
  stateDir: string;
  dailyBudget: number;
  fetch?: typeof fetch;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
  log?: (line: string, extra?: Record<string, string | number>) => void;
  /** Sent with every request; `DEFAULT_USER_AGENT` when not given. */
  userAgent?: string;
}

export const BASE_URL = "https://mapgenie.io";
/**
 * The companion says what it is. Since 2026-12-08 Map Genie's CDN (Fastly) answers a browser's
 * user agent on a connection that is not a browser's with its client challenge, and lets an
 * honest one through.
 */
export const DEFAULT_USER_AGENT =
  "game-companion (self-hosted; reads its owner's Map Genie progress)";

/** The user agent with the companion's version in it. */
export function userAgentFor(version: string): string {
  return `game-companion/${version} (self-hosted; reads its owner's Map Genie progress)`;
}

const STATE_FILE = "state.json";
/** What the canary asks for: in the allowlist already, and the first thing a sign-in needs. */
const LOGIN_PROBE_PATH = "/login";
const MIN_GAP_MS = 2000;
const REQUEST_TIMEOUT_MS = 25_000;
const BACKOFF_START_MS = 60_000;
const BACKOFF_MAX_MS = 1_800_000;
const CHALLENGE_BLOCK_MS = 86_400_000;

/** Everything Map Genie may be asked for. All of it reads, except the sign-in form. */
const GET_PATHS: readonly RegExp[] = [
  /^\/sitemap\.xml$/,
  /^\/login$/,
  /^\/[a-z0-9-]+\/maps\/[a-z0-9-]+$/,
  /^\/api\/v1\/maps\/\d+\/data$/,
  /^\/api\/v1\/user\/map-data\/\d+$/,
];
const POST_PATHS: readonly RegExp[] = [/^\/login$/];

/** Whether this method and path (the whole path: no query, no fragment) may be requested. */
export function isAllowed(method: string, path: string): boolean {
  const paths = method === "GET" ? GET_PATHS : method === "POST" ? POST_PATHS : [];
  return paths.some((re) => re.test(path));
}

const KINDS: readonly RequestKind[] = ["page", "map_data", "user", "login"];
const RESULTS: readonly RequestResult[] = ["ok", "error", "rejected"];

type Rec = Record<string, unknown>;
const isRec = (v: unknown): v is Rec => typeof v === "object" && v !== null && !Array.isArray(v);
/**
 * A stored time or count, at most `max`. Anything that is not a whole number ≥ 0 (a damaged or
 * missing field) reads as `max`, the most restrictive value: damage never lifts a limit.
 */
const bounded = (v: unknown, max: number): number =>
  typeof v === "number" && Number.isSafeInteger(v) && v >= 0 ? Math.min(v, max) : max;
const DAY_TEXT = /^\d{4}-\d{2}-\d{2}$/;

function realSleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms).unref();
  });
}

/**
 * The only way out to Map Genie. Every request passes the read-only allowlist, runs alone and
 * at least 2 s after the one before, and spends from a daily budget; a 429 or 5xx starts a
 * doubling backoff and a bot-check page stops everything for a day. The budget, backoff and
 * challenge block are kept in `<stateDir>/state.json`, so a restart does not forget them.
 *
 * Errors and log lines carry fixed text and numbers only: never a URL, a header or a body.
 */
export class MapGenieHttp {
  private readonly dir: string;
  private readonly file: string;
  private readonly dailyBudget: number;
  private readonly doFetch: typeof fetch;
  private readonly now: () => number;
  private readonly sleep: (ms: number) => Promise<void>;
  private readonly log: (line: string, extra?: Record<string, string | number>) => void;
  private readonly userAgent: string;

  private day = "";
  private count = 0;
  private challengeUntil = 0;
  private backoffUntil = 0;
  /** The length of the backoff last set; 0 once a reply has reset it. */
  private backoffMs = 0;

  /** When the previous request ended; not kept across a restart. */
  private lastEndedAt = -Infinity;
  private budgetLoggedDay = "";
  private readonly counts = new Map<string, number>();
  /** Requests run strictly one at a time. */
  private queue: Promise<void> = Promise.resolve();
  /** State writes run one at a time; each saves the state as it is when it runs. */
  private writes: Promise<boolean> = Promise.resolve(true);
  /** The last state write failed: said once, until one succeeds. */
  private writeFailing = false;
  private tempSeq = 0;

  constructor(opts: MapGenieHttpOptions) {
    this.dir = opts.stateDir;
    this.file = join(opts.stateDir, STATE_FILE);
    this.dailyBudget = opts.dailyBudget;
    this.doFetch = opts.fetch ?? fetch;
    this.now = opts.now ?? Date.now;
    this.sleep = opts.sleep ?? realSleep;
    this.log = opts.log ?? (() => undefined);
    this.userAgent = opts.userAgent ?? DEFAULT_USER_AGENT;
  }

  /** Reads `<stateDir>/state.json`. A missing file starts fresh; a damaged one never lifts a limit. Never rejects. */
  async load(): Promise<void> {
    let raw: string;
    try {
      raw = await readFile(this.file, "utf8");
    } catch (err) {
      // Only a file that is not there is a fresh start.
      if ((err as NodeJS.ErrnoException).code !== "ENOENT") this.spendToday();
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      parsed = null;
    }
    if (!isRec(parsed)) {
      this.spendToday();
      return;
    }
    const now = this.now();
    if (typeof parsed.day === "string" && DAY_TEXT.test(parsed.day)) {
      this.day = parsed.day;
      this.count = bounded(parsed.count, this.dailyBudget);
    } else {
      this.day = this.today();
      this.count = this.dailyBudget;
    }
    // No stored value can block for longer than the block it stands for.
    this.challengeUntil = bounded(parsed.challengeUntil, now + CHALLENGE_BLOCK_MS);
    this.backoffUntil = bounded(parsed.backoffUntil, now + BACKOFF_MAX_MS);
    this.backoffMs = bounded(parsed.backoffMs, BACKOFF_MAX_MS);
  }

  /**
   * A state file that is there but cannot be used may have held a spent budget: today's is
   * treated as spent, so nothing goes out (and the file is not replaced) before the next UTC day.
   */
  private spendToday(): void {
    this.day = this.today();
    this.count = this.dailyBudget;
    this.log("mapgenie state file unusable; budget treated as spent");
  }

  /**
   * Makes one request, after the checks and the wait. Throws `MapGenieBlocked` when it may not
   * be made and `MapGenieHttpError` when it failed; any other reply is returned as it came,
   * redirects included (they are not followed).
   */
  request(
    method: "GET" | "POST",
    path: string,
    kind: RequestKind,
    init: { headers?: Record<string, string>; body?: string } = {},
  ): Promise<HttpReply> {
    if (!isAllowed(method, path)) return Promise.reject(new MapGenieBlocked("forbidden"));
    return this.enqueue(() => this.run(method, path, kind, init, false));
  }

  /**
   * The canary's one request: the sign-in form, asked for with no cookie. It waits its turn,
   * keeps the spacing, spends from the budget and respects a backoff like any other, but it is
   * made during a challenge block, and a challenge in its reply starts none: it only looks. The
   * reply is handed back as it came, for the caller to judge; it is not counted.
   */
  probe(): Promise<HttpReply> {
    return this.enqueue(() =>
      this.run("GET", LOGIN_PROBE_PATH, null, { headers: { Accept: "text/html" } }, true),
    );
  }

  private enqueue(task: () => Promise<HttpReply>): Promise<HttpReply> {
    const run = this.queue.then(task);
    this.queue = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  record(kind: RequestKind, result: RequestResult): void {
    const key = `${kind}/${result}`;
    this.counts.set(key, (this.counts.get(key) ?? 0) + 1);
  }

  /** Blocks every request for 24 h from now, and saves that. */
  stopForChallenge(): void {
    this.challengeUntil = this.now() + CHALLENGE_BLOCK_MS;
    this.log("mapgenie challenge block");
    void this.save();
  }

  /** Requests left today. */
  remaining(): number {
    const spent = this.today() === this.day ? this.count : 0;
    return Math.max(0, this.dailyBudget - spent);
  }

  /** Every kind and result, in a fixed order, zeros included. */
  counters(): { kind: RequestKind; result: RequestResult; value: number }[] {
    return KINDS.flatMap((kind) =>
      RESULTS.map((result) => ({
        kind,
        result,
        value: this.counts.get(`${kind}/${result}`) ?? 0,
      })),
    );
  }

  budgetExhausted(): boolean {
    return this.remaining() === 0;
  }

  challengeBlocked(): boolean {
    return this.now() < this.challengeUntil;
  }

  /** Settles when the state writes queued so far are done. */
  async settled(): Promise<void> {
    await this.writes;
  }

  private today(): string {
    return new Date(this.now()).toISOString().slice(0, 10);
  }

  /** A new UTC day starts the count again. */
  private rollDay(): void {
    const today = this.today();
    if (today !== this.day) {
      this.day = today;
      this.count = 0;
    }
  }

  private checkBlocks(probe: boolean): void {
    if (!probe && this.challengeBlocked()) throw new MapGenieBlocked("challenge");
    if (this.now() < this.backoffUntil) throw new MapGenieBlocked("backoff");
  }

  /**
   * One request's turn: nothing else is in flight while this runs. `kind` is null for the
   * canary's probe, which is not counted; `probe` lets it past a challenge block.
   */
  private async run(
    method: "GET" | "POST",
    path: string,
    kind: RequestKind | null,
    init: { headers?: Record<string, string>; body?: string },
    probe: boolean,
  ): Promise<HttpReply> {
    // Checked again here, so nothing reaches `fetch` without having passed it.
    if (!isAllowed(method, path)) throw new MapGenieBlocked("forbidden");
    this.checkBlocks(probe);
    this.rollDay();
    if (this.count >= this.dailyBudget) {
      if (this.budgetLoggedDay !== this.day) {
        this.budgetLoggedDay = this.day;
        this.log("mapgenie budget exhausted");
      }
      throw new MapGenieBlocked("budget");
    }

    const wait = this.lastEndedAt + MIN_GAP_MS - this.now();
    if (wait > 0) await this.sleep(wait);

    // A block may have been set during the wait (`stopForChallenge` is public), and the wait
    // may have crossed midnight.
    this.checkBlocks(probe);
    this.rollDay();
    this.count += 1;
    // On disk before the request goes out, so a crash cannot hand the request back. If it cannot
    // be written, a restart would forget the limits: the request is not made at all.
    if (!(await this.save())) {
      this.count -= 1;
      throw new MapGenieBlocked("state");
    }

    const reply = await this.send(method, path, init);
    if (reply === null) {
      if (kind !== null) this.record(kind, "error");
      throw new MapGenieHttpError(null);
    }

    const { status } = reply;
    if (!probe && (status === 403 || status === 503) && CHALLENGE.test(reply.text)) {
      this.stopForChallenge();
      if (kind !== null) this.record(kind, "error");
      await this.writes;
      throw new MapGenieBlocked("challenge");
    }
    if (status === 429 || (status >= 500 && status <= 599)) {
      if (kind !== null) this.record(kind, "error");
      this.backoffMs =
        this.backoffMs === 0 ? BACKOFF_START_MS : Math.min(this.backoffMs * 2, BACKOFF_MAX_MS);
      this.backoffUntil = this.now() + this.backoffMs;
      this.log("mapgenie backoff", { ms: this.backoffMs });
      await this.save();
      throw new MapGenieHttpError(status);
    }
    if (this.backoffMs !== 0 || this.backoffUntil !== 0) {
      this.backoffMs = 0;
      this.backoffUntil = 0;
      await this.save();
    }
    // The account counts the `user` and `login` replies it is handed.
    if (kind === "page" || kind === "map_data") {
      this.record(kind, status >= 200 && status <= 299 ? "ok" : "error");
    }
    return reply;
  }

  /** The reply with its body read, or null when none arrived within the timeout. */
  private async send(
    method: "GET" | "POST",
    path: string,
    init: { headers?: Record<string, string>; body?: string },
  ): Promise<HttpReply | null> {
    const controller = new AbortController();
    // The deadline covers the body too: the timer is cleared only after the text is read.
    const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    timer.unref();
    try {
      const response = await this.doFetch(BASE_URL + path, {
        method,
        headers: { "User-Agent": this.userAgent, ...init.headers },
        ...(init.body === undefined ? {} : { body: init.body }),
        redirect: "manual",
        signal: controller.signal,
      });
      const text = await response.text();
      return { status: response.status, headers: response.headers, text };
    } catch {
      // Nothing of the error is kept: a header-validation TypeError quotes the header's value.
      return null;
    } finally {
      clearTimeout(timer);
      this.lastEndedAt = this.now();
    }
  }

  /**
   * Queues a write of the state and tells whether it was written. A failure is logged once per
   * run of failures; the state stays in memory, and the next request is refused until a write
   * succeeds.
   */
  private save(): Promise<boolean> {
    this.writes = this.writes.then(async () => {
      try {
        await this.write();
      } catch {
        if (!this.writeFailing) this.log("mapgenie state write failed");
        this.writeFailing = true;
        return false;
      }
      this.writeFailing = false;
      return true;
    });
    return this.writes;
  }

  /** Write-then-rename, so a failure at any point leaves the previous file whole. */
  private async write(): Promise<void> {
    const temp = `${this.file}.${process.pid}.${++this.tempSeq}.tmp`;
    const body = JSON.stringify({
      day: this.day,
      count: this.count,
      challengeUntil: this.challengeUntil,
      backoffUntil: this.backoffUntil,
      backoffMs: this.backoffMs,
    });
    try {
      await mkdir(this.dir, { recursive: true, mode: 0o700 });
      await chmod(this.dir, 0o700);
      await writeFile(temp, `${body}\n`, { mode: 0o600 });
      await chmod(temp, 0o600);
      await rename(temp, this.file);
    } catch (err) {
      await rm(temp, { force: true }).catch(() => undefined);
      throw err;
    }
  }
}
