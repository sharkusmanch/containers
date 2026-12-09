import { MapGenieBlocked, type HttpReply, type MapGenieHttp } from "./mapgenie-http.js";
import { CHALLENGE, loginToken } from "./mapgenie-parse.js";

/** What the last check saw: the sign-in form, a bot check, or neither. */
export type CanaryResult = "ok" | "challenge" | "error";

export interface CanarySnapshot {
  result: CanaryResult | null;
  /** When that check was made, in milliseconds; null before the first. */
  checkedAt: number | null;
}

export interface MapGenieCanaryOptions {
  http: Pick<MapGenieHttp, "probe">;
  /** Time between two checks; 0 turns the canary off. */
  intervalMs: number;
  /** Time from `start` to the first check. */
  firstDelayMs?: number;
  now?: () => number;
  log?: (line: string, extra?: Record<string, string | number>) => void;
}

const FIRST_DELAY_MS = 60_000;

/** The sign-in form first: the real one loads a CAPTCHA script, so it matches `CHALLENGE` too. */
function judge(reply: HttpReply): CanaryResult {
  if (reply.status === 200 && loginToken(reply.text) !== null) return "ok";
  if (CHALLENGE.test(reply.text)) return "challenge";
  return "error";
}

/**
 * Asks Map Genie for its sign-in form on a timer, whether or not a game is being played, so a
 * bot check or an outage shows up in the metrics before the next session needs the site. It
 * signs nothing in and changes no block: reads go on deciding for themselves.
 */
export class MapGenieCanary {
  private readonly http: Pick<MapGenieHttp, "probe">;
  private readonly intervalMs: number;
  private readonly firstDelayMs: number;
  private readonly now: () => number;
  private readonly log: (line: string, extra?: Record<string, string | number>) => void;

  private result: CanaryResult | null = null;
  private checkedAt: number | null = null;
  private timer: NodeJS.Timeout | null = null;

  constructor(opts: MapGenieCanaryOptions) {
    this.http = opts.http;
    this.intervalMs = opts.intervalMs;
    this.firstDelayMs = opts.firstDelayMs ?? FIRST_DELAY_MS;
    this.now = opts.now ?? Date.now;
    this.log = opts.log ?? (() => undefined);
  }

  /** The first check after `firstDelayMs`, then one every `intervalMs`. Does nothing with 0. */
  start(): void {
    if (this.intervalMs === 0 || this.timer !== null) return;
    this.timer = setTimeout(() => {
      void this.check();
      this.timer = setInterval(() => void this.check(), this.intervalMs);
      this.timer.unref();
    }, this.firstDelayMs);
    this.timer.unref();
  }

  stop(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      clearInterval(this.timer);
      this.timer = null;
    }
  }

  /**
   * One check. Returns what it saw, or null when the HTTP layer would not send (budget, backoff,
   * a state file it cannot write): the last result then stands. Never rejects.
   */
  async check(): Promise<CanaryResult | null> {
    let result: CanaryResult;
    try {
      result = judge(await this.http.probe());
    } catch (err) {
      if (err instanceof MapGenieBlocked) return null;
      result = "error";
    }
    if (result !== this.result) this.log("mapgenie canary", { result });
    this.result = result;
    this.checkedAt = this.now();
    return result;
  }

  snapshot(): CanarySnapshot {
    return { result: this.result, checkedAt: this.checkedAt };
  }
}
