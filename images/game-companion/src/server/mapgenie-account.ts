import { randomBytes, scrypt } from "node:crypto";
import { chmod, mkdir, readFile, rename, rm, stat, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { promisify } from "node:util";
import {
  BASE_URL,
  MapGenieBlocked,
  MapGenieHttpError,
  type HttpReply,
  type MapGenieHttp,
} from "./mapgenie-http.js";
import { CHALLENGE, MapGenieShapeError, loginToken } from "./mapgenie-parse.js";

const SESSION_FILE = "session.json";
const BLOCK_FILE = "signin-block.json";
const SIGNIN_FILE = "signin.json";
const SIGNIN_BLOCK_MS = 86_400_000;
/** The least time between the starts of two sign-ins, whatever became of the first. */
const SIGNIN_FLOOR_MS = 3_600_000;
const LOGIN_PATH = "/login";
const REDACTED = "[redacted]";
/** Shorter values are left alone: blanking them would shred ordinary text. */
const MIN_SECRET_LENGTH = 3;
/** How many cookie values the redactor keeps: far more than the jar holds at once. */
const ROTATING_LIMIT = 64;

const CHALLENGE_PATH = /challenge|captcha|verify/i;
const PASSWORD_INPUT = /name=["']?password/i;
const SALT_TEXT = /^[0-9a-f]{32}$/;
const FINGERPRINT_TEXT = /^[0-9a-f]{64}$/;

const scryptAsync = promisify(scrypt) as (
  password: string,
  salt: string,
  keylen: number,
) => Promise<Buffer>;

type Rec = Record<string, unknown>;
const isRec = (v: unknown): v is Rec => typeof v === "object" && v !== null && !Array.isArray(v);

/** A value in every form it could take in a line of text, short forms left out. */
function forms(value: string): string[] {
  const out = new Set([
    value,
    encodeURIComponent(value),
    new URLSearchParams({ v: value }).toString().slice(2),
    JSON.stringify(value).slice(1, -1),
    value.replace(/['"\\]/g, "\\$&"),
    value.trim().split(/\s+/).join(" "),
  ]);
  try {
    out.add(decodeURIComponent(value));
  } catch {
    // Not URL-encoded: it has no decoded form.
  }
  return [...out].filter((form) => form.length >= MIN_SECRET_LENGTH);
}

/**
 * Blanks remembered values out of text. A value is remembered in every form it could take in a
 * line of text: as it is, URL-encoded and -decoded, form-encoded, escaped as in JSON or a quoted
 * string, and with its whitespace collapsed.
 *
 * Two kinds of value. Permanent ones (`remember`: the credentials, the login token) are kept for
 * good and are few. Rotating ones (`rememberRotating`: cookie values, which the site replaces on
 * every reply) are kept only while among the 64 most recently remembered, so the redactor's
 * size and the cost of `redact` stay bounded however long the process runs.
 */
export class Redactor {
  private readonly permanent = new Set<string>();
  /** Value → its forms, least recently remembered first. */
  private readonly rotating = new Map<string, string[]>();

  remember(...values: (string | null | undefined)[]): void {
    for (const value of values) {
      if (!value) continue;
      for (const form of forms(value)) this.permanent.add(form);
    }
  }

  /** Remembers values that will be replaced by newer ones. Remembering one again keeps it. */
  rememberRotating(...values: (string | null | undefined)[]): void {
    for (const value of values) {
      if (!value) continue;
      const known = this.rotating.get(value);
      // Deleted and set again, so it becomes the most recent.
      this.rotating.delete(value);
      this.rotating.set(value, known ?? forms(value));
      if (this.rotating.size > ROTATING_LIMIT) {
        const oldest = this.rotating.keys().next();
        if (!oldest.done) this.rotating.delete(oldest.value);
      }
    }
  }

  /**
   * Every character that any form covers is blanked, each run of them as one `[redacted]`: so a
   * short form never cuts a longer one in two, overlapping values go whole, and no form is ever
   * looked for in the replacement text. Plain substring search: no pattern is built.
   */
  redact(text: string): string {
    if (text.length < MIN_SECRET_LENGTH) return text;
    let covered: Uint8Array | null = null;
    const mark = (form: string): void => {
      for (let at = text.indexOf(form); at !== -1; at = text.indexOf(form, at + 1)) {
        covered ??= new Uint8Array(text.length);
        covered.fill(1, at, at + form.length);
      }
    };
    for (const form of this.permanent) mark(form);
    for (const list of this.rotating.values()) for (const form of list) mark(form);
    if (covered === null) return text;

    const mask: Uint8Array = covered;
    let out = "";
    let from = 0;
    for (let i = 0; i < text.length; i += 1) {
      if (mask[i] !== 1) continue;
      out += text.slice(from, i) + REDACTED;
      while (i < text.length && mask[i] === 1) i += 1;
      from = i;
    }
    return out + text.slice(from);
  }
}

export type LogSink = (line: string, extra?: Record<string, string | number>) => void;

/**
 * A log function that passes the line and every string value of `extra` through the redactor
 * before the sink sees them. Redacting what is already redacted changes nothing, so a line may
 * pass through two of these.
 */
export function redactingLog(redactor: Redactor, sink: LogSink): LogSink {
  return (line, extra) => {
    if (extra === undefined) {
      sink(redactor.redact(line));
      return;
    }
    const safe: Record<string, string | number> = {};
    for (const [key, value] of Object.entries(extra)) {
      safe[key] = typeof value === "string" ? redactor.redact(value) : value;
    }
    sink(redactor.redact(line), safe);
  };
}

export type SignInCause =
  | "blocked"
  | "wrong email or password"
  | "challenge or CAPTCHA"
  | "no login token"
  | "rejected after sign-in"
  | `HTTP ${number}`;

/** Sign-in failed, or is blocked after a failure. The text is fixed: nothing of the reply is in it. */
export class MapGenieSignInError extends Error {
  constructor(readonly signInCause: SignInCause) {
    super(`Map Genie sign-in failed: ${signInCause}`);
    this.name = "MapGenieSignInError";
  }
}

export interface MapGenieAccountOptions {
  http: Pick<MapGenieHttp, "request" | "record" | "stopForChallenge" | "challengeBlocked">;
  email: string;
  password: string;
  stateDir: string;
  redactor: Redactor;
  now?: () => number;
  log?: (line: string, extra?: Record<string, string | number>) => void;
}

/** The path a redirect points at, or null when the reply is not a redirect with a usable Location. */
function redirectPath(reply: HttpReply): string | null {
  if (reply.status < 300 || reply.status > 399) return null;
  const location = reply.headers.get("location");
  if (!location) return null;
  try {
    const path = new URL(location, `${BASE_URL}/`).pathname;
    return path.length > 1 ? path.replace(/\/+$/, "") : path;
  } catch {
    return null;
  }
}

/** Whether the sign-in form's reply says the account is signed in: a redirect away from the form. */
function signedIn(reply: HttpReply): boolean {
  const target = redirectPath(reply);
  return target !== null && target !== LOGIN_PATH && !CHALLENGE_PATH.test(target);
}

/**
 * Why a sign-in reply is a failure. `sent` tells whether it answers the credentials (the POST)
 * or only the request for the form (the GET).
 */
function failureCause(reply: HttpReply, sent: boolean): SignInCause {
  const { status, text } = reply;
  const target = redirectPath(reply);
  const form = (status === 200 || status === 422) && PASSWORD_INPUT.test(text);
  // Before the challenge test: the real login page loads a CAPTCHA script, so it says "captcha".
  if (sent && (target === LOGIN_PATH || form)) return "wrong email or password";
  // The form itself, asked for and served, is not a challenge either: its token was not found.
  if (!sent && form) return "no login token";
  if ((target !== null && CHALLENGE_PATH.test(target)) || CHALLENGE.test(text)) {
    return "challenge or CAPTCHA";
  }
  if (status === 200 && loginToken(text) === null) return "no login token";
  return `HTTP ${status}`;
}

/** What a reply to the user read says about the session. */
function sessionRejected(reply: HttpReply): boolean {
  if (reply.status === 401 || reply.status === 419) return true;
  return redirectPath(reply) === LOGIN_PATH;
}

/**
 * The signed-in side of Map Genie: one read, the user's data for a map, with the owner's session.
 *
 * The session's cookies are kept in `<stateDir>/session.json` and reused. A rejected session is
 * answered by one sign-in and one retry. A sign-in that gets any reply but success is not tried
 * again for 24 h, or until the credentials change: `signin-block.json` holds when, why, and a
 * salted scrypt fingerprint of the credentials that failed. No reply at all (the network, a
 * timeout) does not block.
 *
 * Apart from that block, no two sign-ins are sent within an hour: `signin.json` holds when the
 * last one's credentials went out, whether or not an answer came. So a session that Map Genie
 * accepts and then rejects, or a sign-in that times out, costs one sign-in an hour and not one
 * every poll. A sign-in refused for that reason counts as blocked until the hour is over.
 *
 * Errors and log lines carry fixed text only: never a reply, a header, a cookie or a credential.
 */
export class MapGenieAccount {
  private readonly http: MapGenieAccountOptions["http"];
  private readonly email: string;
  private readonly password: string;
  private readonly dir: string;
  private readonly sessionFile: string;
  private readonly blockFile: string;
  private readonly signInFile: string;
  private readonly redactor: Redactor;
  private readonly now: () => number;
  /** Every line and value goes through the redactor on its way out. */
  private readonly log: LogSink;

  private readonly jar = new Map<string, string>();
  /** The jar differs from `session.json`. */
  private dirty = false;
  /**
   * When the sign-in that blocks further ones failed, or null. Set only for the credentials in
   * use: the fingerprint is compared once, in `load()`, so `signInBlocked()` only reads a clock.
   */
  private blockedAt: number | null = null;
  /** When the last sign-in's credentials were sent, answered or not; null before any. */
  private lastSignInAt: number | null = null;
  /** A sign-in was refused for coming within the hour of the last: cleared by the next one sent. */
  private floorHit = false;
  /** Reads run strictly one at a time, so two of them cannot both sign in. */
  private queue: Promise<void> = Promise.resolve();
  private tempSeq = 0;

  constructor(opts: MapGenieAccountOptions) {
    this.http = opts.http;
    this.email = opts.email;
    this.password = opts.password;
    this.dir = opts.stateDir;
    this.sessionFile = join(opts.stateDir, SESSION_FILE);
    this.blockFile = join(opts.stateDir, BLOCK_FILE);
    this.signInFile = join(opts.stateDir, SIGNIN_FILE);
    this.redactor = opts.redactor;
    this.now = opts.now ?? Date.now;
    this.log = redactingLog(opts.redactor, opts.log ?? (() => undefined));
    this.redactor.remember(opts.email, opts.password);
  }

  /** Reads the saved session and the sign-in block. Never rejects. */
  async load(): Promise<void> {
    await this.loadSession();
    await this.loadBlock();
    await this.loadSignIn();
  }

  /**
   * Whether sign-in is held off: by a failed one with these credentials, for a day, or by one
   * that was refused for coming within the hour of the last, until that hour is over.
   */
  signInBlocked(): boolean {
    if (this.blockedAt !== null && this.now() < this.blockedAt + SIGNIN_BLOCK_MS) return true;
    return this.floorHit && this.withinFloor();
  }

  /** Whether the last sign-in was sent less than an hour ago. */
  private withinFloor(): boolean {
    return this.lastSignInAt !== null && this.now() < this.lastSignInAt + SIGNIN_FLOOR_MS;
  }

  /**
   * The signed-in user's data for a map, as parsed JSON. Throws `MapGenieSignInError` when not
   * signed in, `MapGenieHttpError` or `MapGenieBlocked` as the HTTP layer does, and
   * `MapGenieShapeError` for a reply that is not a JSON object.
   */
  userMapData(mapId: number, referer: string): Promise<unknown> {
    const run = this.queue.then(() => this.read(mapId, referer));
    this.queue = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  private async read(mapId: number, referer: string): Promise<unknown> {
    // Before anything is sent, whatever the jar holds.
    if (this.signInBlocked()) throw new MapGenieSignInError("blocked");
    let signedInHere = false;
    if (this.jar.size === 0) {
      await this.signIn();
      signedInHere = true;
    }
    const path = `/api/v1/user/map-data/${mapId}`;
    for (;;) {
      // An error thrown here is the HTTP layer's, and already counted by it.
      const reply = await this.http.request("GET", path, "user", {
        headers: this.userHeaders(referer),
      });
      this.absorb(reply.headers);
      const ok = reply.status >= 200 && reply.status <= 299;
      const blank = reply.text.trim() === "";
      let data: unknown;
      let json = false;
      if (ok && !blank) {
        try {
          data = JSON.parse(reply.text);
          json = true;
        } catch {
          // Nothing of the error is kept: a JSON SyntaxError quotes the text it failed on.
        }
      }

      // A page where JSON belongs is the sign-in page, or one like it.
      if (sessionRejected(reply) || (ok && !blank && !json)) {
        this.http.record("user", "rejected");
        if (signedInHere) {
          await this.block("rejected after sign-in");
          throw new MapGenieSignInError("rejected after sign-in");
        }
        await this.signIn();
        signedInHere = true;
        continue;
      }
      if (!ok) {
        this.http.record("user", "error");
        throw new MapGenieHttpError(reply.status);
      }
      if (this.dirty) await this.saveSession();
      if (!isRec(data)) {
        this.http.record("user", "error");
        throw new MapGenieShapeError("Map Genie user data is not a JSON object");
      }
      this.http.record("user", "ok");
      return data;
    }
  }

  private userHeaders(referer: string): Record<string, string> {
    const headers: Record<string, string> = {
      Accept: "application/json",
      "X-Requested-With": "XMLHttpRequest",
      Referer: referer,
    };
    const xsrf = this.jar.get("XSRF-TOKEN");
    if (xsrf !== undefined) {
      try {
        headers["X-XSRF-TOKEN"] = decodeURIComponent(xsrf);
      } catch {
        headers["X-XSRF-TOKEN"] = xsrf;
      }
    }
    if (this.jar.size > 0) headers.Cookie = this.cookieHeader();
    return headers;
  }

  private cookieHeader(): string {
    return [...this.jar].map(([name, value]) => `${name}=${value}`).join("; ");
  }

  /**
   * One sign-in attempt. Returns signed in, with the session saved and any block lifted. Throws
   * `MapGenieSignInError`, with further sign-ins blocked, when Map Genie answered anything else;
   * rethrows the HTTP layer's error, with no block, when no attempt got an answer.
   */
  private async signIn(): Promise<void> {
    // Nothing would be sent, so nothing failed: no sign-in block, and the jar is left as it is.
    // (A challenge thrown further down comes from a reply, and does block.)
    if (this.http.challengeBlocked()) throw new MapGenieBlocked("challenge");
    // One sign-in an hour at most, however the last one ended. Nothing is sent, the jar is left
    // as it is, and reads are refused before any request until the hour is over.
    if (this.withinFloor()) {
      if (!this.floorHit) this.log("mapgenie sign-in held off: one was sent within the hour");
      this.floorHit = true;
      throw new MapGenieSignInError("blocked");
    }
    // A fresh sign-in: no stale session or remember cookie goes with it.
    this.jar.clear();
    this.dirty = true;
    let cause: SignInCause | null;
    try {
      cause = await this.attempt();
    } catch (err) {
      this.jar.clear();
      this.dirty = false;
      // Errors the HTTP layer threw are counted there, and a challenge already stopped there.
      if (err instanceof MapGenieHttpError && err.status !== null) {
        return this.fail(`HTTP ${err.status}`);
      }
      if (err instanceof MapGenieBlocked && err.reason === "challenge") {
        return this.fail("challenge or CAPTCHA");
      }
      throw err;
    }
    if (cause === null) return;
    this.http.record("login", "rejected");
    if (cause === "challenge or CAPTCHA") this.http.stopForChallenge();
    return this.fail(cause);
  }

  /**
   * The two requests of a sign-in. Returns null when signed in, else why not. Replies that were
   * good are counted here; the caller counts the one it is handed a cause for as `rejected`.
   */
  private async attempt(): Promise<SignInCause | null> {
    const page = await this.http.request("GET", LOGIN_PATH, "login", {
      headers: { Accept: "text/html,application/xhtml+xml,*/*;q=0.8", Referer: `${BASE_URL}/` },
    });
    this.absorb(page.headers);
    if (page.status !== 200) {
      // Counted as an error, and so not as a rejection too: one count per reply.
      this.http.record("login", "error");
      const cause = failureCause(page, false);
      if (cause === "challenge or CAPTCHA") this.http.stopForChallenge();
      return this.fail(cause);
    }
    const token = loginToken(page.text);
    if (token === null) return failureCause(page, false);
    this.redactor.remember(token);
    this.http.record("login", "ok");

    const body = new URLSearchParams({
      _token: token,
      email: this.email,
      password: this.password,
      remember: "on",
    }).toString();
    const headers: Record<string, string> = {
      "Content-Type": "application/x-www-form-urlencoded",
      Origin: BASE_URL,
      Referer: BASE_URL + LOGIN_PATH,
    };
    if (this.jar.size > 0) headers.Cookie = this.cookieHeader();
    // Noted before the credentials go out: a crash or a timeout must not make the next one early.
    await this.noteSignIn();
    const reply = await this.http.request("POST", LOGIN_PATH, "login", { headers, body });
    this.absorb(reply.headers);
    if (!signedIn(reply)) return failureCause(reply, true);

    this.http.record("login", "ok");
    await this.saveSession();
    await this.clearBlock();
    this.log("mapgenie signed in");
    return null;
  }

  /** Blocks further sign-ins and throws. */
  private async fail(cause: SignInCause): Promise<never> {
    await this.block(cause);
    throw new MapGenieSignInError(cause);
  }

  /** Starts the 24 h without a sign-in, in memory at once and then on disk. */
  private async block(cause: SignInCause): Promise<void> {
    this.blockedAt = this.now();
    this.jar.clear();
    this.dirty = false;
    this.log("mapgenie sign-in failed", { cause });
    // The saved cookies go too: after a change of credentials they must not be tried, and with
    // another email they would read the old account.
    try {
      await rm(this.sessionFile, { force: true });
    } catch {
      this.log("mapgenie session removal failed");
    }
    await this.writeBlock(this.blockedAt, cause);
  }

  /** Records that a sign-in is being sent now. Never rejects: memory holds it until a restart. */
  private async noteSignIn(): Promise<void> {
    this.lastSignInAt = this.now();
    this.floorHit = false;
    try {
      await this.writePrivate(this.signInFile, { lastSignInAt: this.lastSignInAt });
    } catch {
      this.log("mapgenie sign-in time write failed");
    }
  }

  /**
   * Reads `signin.json`. A file that is there but cannot be used may have held a recent time,
   * and a time not yet reached cannot be when a sign-in was sent: the hour starts now for both.
   */
  private async loadSignIn(): Promise<void> {
    let raw: string;
    try {
      raw = await readFile(this.signInFile, "utf8");
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "ENOENT") this.lastSignInAt = this.now();
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      parsed = null;
    }
    const at = isRec(parsed) ? parsed.lastSignInAt : null;
    const now = this.now();
    this.lastSignInAt = typeof at === "number" && Number.isFinite(at) ? Math.min(at, now) : now;
  }

  private async fingerprint(salt: string): Promise<string> {
    const key = await scryptAsync(`${this.email}\n${this.password}`, salt, 32);
    const hex = key.toString("hex");
    this.redactor.remember(hex);
    return hex;
  }

  /** Never rejects: a block that cannot be written still stands in memory, until a restart. */
  private async writeBlock(at: number, cause: string): Promise<void> {
    try {
      const salt = randomBytes(16).toString("hex");
      const fingerprint = await this.fingerprint(salt);
      await this.writePrivate(this.blockFile, { at, cause, salt, fingerprint });
    } catch {
      this.log("mapgenie sign-in block write failed");
    }
  }

  private async clearBlock(): Promise<void> {
    this.blockedAt = null;
    try {
      await rm(this.blockFile, { force: true });
    } catch {
      this.log("mapgenie sign-in block removal failed");
    }
  }

  /**
   * Reads `signin-block.json`. A block made for other credentials is no block. A file that is
   * there but cannot be used may have been one: sign-ins are blocked for a day from now.
   */
  private async loadBlock(): Promise<void> {
    let raw: string;
    try {
      raw = await readFile(this.blockFile, "utf8");
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "ENOENT") await this.blockUnreadable();
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      parsed = null;
    }
    if (
      !isRec(parsed) ||
      typeof parsed.at !== "number" ||
      !Number.isFinite(parsed.at) ||
      typeof parsed.salt !== "string" ||
      !SALT_TEXT.test(parsed.salt) ||
      typeof parsed.fingerprint !== "string" ||
      !FINGERPRINT_TEXT.test(parsed.fingerprint)
    ) {
      await this.blockUnreadable();
      return;
    }
    this.redactor.remember(parsed.fingerprint);
    let same: boolean;
    try {
      same = (await this.fingerprint(parsed.salt)) === parsed.fingerprint;
    } catch {
      await this.blockUnreadable();
      return;
    }
    if (!same) return; // The credentials changed: they get their own attempt.
    const now = this.now();
    if (parsed.at > now) {
      // A time not yet reached cannot be when a sign-in failed: the day starts now, once.
      this.blockedAt = now;
      await this.writeBlock(now, typeof parsed.cause === "string" ? parsed.cause : "blocked");
      return;
    }
    this.blockedAt = parsed.at;
  }

  private async blockUnreadable(): Promise<void> {
    this.blockedAt = this.now();
    this.log("mapgenie sign-in block file unusable; sign-in blocked");
    // Replaced, so the day is counted from now and not again from every restart.
    await this.writeBlock(this.blockedAt, "blocked");
  }

  /** Reads `session.json`. A missing or damaged file is an empty jar: the next read signs in. */
  private async loadSession(): Promise<void> {
    let parsed: unknown;
    try {
      parsed = JSON.parse(await readFile(this.sessionFile, "utf8"));
    } catch {
      return;
    }
    if (!isRec(parsed)) return;
    for (const [name, value] of Object.entries(parsed)) {
      if (name !== "" && typeof value === "string") {
        this.jar.set(name, value);
      }
    }
    this.redactor.rememberRotating(...this.jar.values());
    try {
      if (((await stat(this.sessionFile)).mode & 0o077) !== 0) {
        await chmod(this.sessionFile, 0o600);
      }
    } catch {
      this.log("mapgenie session file mode not set");
    }
  }

  /** Never rejects: a session that cannot be saved is still good in memory. */
  private async saveSession(): Promise<void> {
    try {
      await this.writePrivate(this.sessionFile, Object.fromEntries(this.jar));
      this.dirty = false;
    } catch {
      this.log("mapgenie session write failed");
    }
  }

  /** Applies a reply's Set-Cookie headers to the jar. */
  private absorb(headers: Headers): void {
    for (const line of headers.getSetCookie()) {
      const parts = line.split(";");
      const first = parts[0] ?? "";
      const eq = first.indexOf("=");
      if (eq <= 0) continue;
      const name = first.slice(0, eq).trim();
      const value = first.slice(eq + 1).trim();
      if (name === "") continue;

      let maxAge: number | null = null;
      let expires: number | null = null;
      for (const attr of parts.slice(1)) {
        const at = attr.indexOf("=");
        if (at < 0) continue;
        const key = attr.slice(0, at).trim().toLowerCase();
        const v = attr.slice(at + 1).trim();
        if (key === "max-age" && /^-?\d+$/.test(v)) maxAge = Number(v);
        else if (key === "expires" && !Number.isNaN(Date.parse(v))) expires = Date.parse(v);
      }
      // Max-Age wins over Expires, as in a browser.
      const gone = maxAge !== null ? maxAge <= 0 : expires !== null && expires <= this.now();
      if (gone || value === "deleted") {
        if (this.jar.delete(name)) this.dirty = true;
      } else if (this.jar.get(name) !== value) {
        this.jar.set(name, value);
        this.dirty = true;
      }
    }
    // Only what is in the jar is a secret (not the "deleted" of a dropped cookie), and all of it
    // is, every time: a cookie set once at sign-in stays among the redactor's most recent.
    this.redactor.rememberRotating(...this.jar.values());
  }

  /** JSON, mode 0600, in the 0700 state directory; write-then-rename, so no file is ever half-written. */
  private async writePrivate(file: string, data: unknown): Promise<void> {
    const temp = `${file}.${process.pid}.${++this.tempSeq}.tmp`;
    try {
      await mkdir(this.dir, { recursive: true, mode: 0o700 });
      await chmod(this.dir, 0o700);
      await writeFile(temp, `${JSON.stringify(data)}\n`, { mode: 0o600 });
      await chmod(temp, 0o600);
      await rename(temp, file);
    } catch (err) {
      await rm(temp, { force: true }).catch(() => undefined);
      throw err;
    }
  }
}
