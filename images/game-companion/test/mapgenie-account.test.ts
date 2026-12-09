import { mkdir, mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  MapGenieAccount,
  MapGenieSignInError,
  Redactor,
  redactingLog,
  type SignInCause,
} from "../src/server/mapgenie-account.js";
import {
  MapGenieBlocked,
  MapGenieHttp,
  MapGenieHttpError,
  type HttpReply,
  type RequestKind,
} from "../src/server/mapgenie-http.js";
import { MapGenieShapeError } from "../src/server/mapgenie-parse.js";

// Every email, password, token and cookie value here is invented.
const EMAIL = "player.one@example.invalid";
const PASSWORD = ' it\'s "quoted" c0rrect;battery=staple&co ';
const TOKEN = "TOKENvalue-login-form-2718281828";
const SESSION = "SESSIONvalue-signed-in-1357924680";
const XSRF = "XSRFvalue-signed-in-2468013579%3D";
const REMEMBER = "REMEMBERvalue-remember-me-4815162342";
const REMEMBER_NAME = "remember_web_0123456789abcdef";
const GUEST_SESSION = "GUESTsession-value-1029384756";
const GUEST_XSRF = "GUESTxsrf-value-5647382910%3D";
const OLD_SESSION = "OLDsession-value-1122334455";
const OLD_XSRF = "OLDxsrf-value-6677889900%3D";
const NEW_SESSION = "NEWsession-value-9988776655";
const OLD = { laravel_session: OLD_SESSION, "XSRF-TOKEN": OLD_XSRF };

const T0 = Date.UTC(2026, 10, 5, 12, 0, 0);
const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const API = "/api/v1/user/map-data/1100";
const REFERER = "https://mapgenie.io/example-quest/maps/town";
const USER_DATA = { locations: { "501": true }, trackedCategoryIds: [3], presets: [] };
const USER_JSON = JSON.stringify(USER_DATA);

// The real login page loads reCAPTCHA: the word alone must not read as a challenge.
const LOGIN_FORM =
  '<input type="email" name="email"><input type="password" name="password">' +
  '<input type="checkbox" name="remember"></form></body></html>';
const LOGIN_HEAD =
  '<html><head><script src="https://www.google.com/recaptcha/api.js"></script></head><body>' +
  '<form method="POST" action="https://mapgenie.io/login">';
const LOGIN_PAGE = `${LOGIN_HEAD}<input type="hidden" name="_token" value="${TOKEN}">${LOGIN_FORM}`;
const LOGIN_PAGE_NO_TOKEN = LOGIN_HEAD + LOGIN_FORM;

type Header = [string, string];
type Reply = { status: number; headers?: Header[]; text?: string } | Error;

const setCookie = (name: string, value: string): Header => [
  "Set-Cookie",
  `${name}=${value}; expires=Fri, 01 Jan 2100 00:00:00 GMT; Max-Age=7200; path=/; secure; httponly; samesite=lax`,
];
const LOGIN_GET: Reply = {
  status: 200,
  headers: [setCookie("XSRF-TOKEN", GUEST_XSRF), setCookie("laravel_session", GUEST_SESSION)],
  text: LOGIN_PAGE,
};
const LOGIN_OK: Reply = {
  status: 302,
  headers: [
    ["Location", "https://mapgenie.io"],
    setCookie("XSRF-TOKEN", XSRF),
    setCookie("laravel_session", SESSION),
    setCookie(REMEMBER_NAME, REMEMBER),
  ],
};
const TO_LOGIN: Reply = { status: 302, headers: [["Location", "https://mapgenie.io/login"]] };
const OK: Reply = { status: 200, text: USER_JSON };
const UNAUTHORIZED: Reply = { status: 401, text: '{"message":"Unauthenticated."}' };

interface Call {
  method: string;
  path: string;
  kind: RequestKind;
  headers: Record<string, string>;
  body: string | undefined;
}

/** Plays the HTTP layer: queued replies per method and path, every call and count kept. */
class Site {
  readonly calls: Call[] = [];
  readonly records: string[] = [];
  stops = 0;
  /** The HTTP layer's own challenge block is active. */
  challenged = false;
  private readonly routes = new Map<string, Reply[]>();

  on(method: "GET" | "POST", path: string, ...replies: Reply[]): this {
    const key = `${method} ${path}`;
    this.routes.set(key, [...(this.routes.get(key) ?? []), ...replies]);
    return this;
  }

  /** A sign-in that works. */
  signIn(): this {
    return this.on("GET", "/login", LOGIN_GET).on("POST", "/login", LOGIN_OK);
  }

  readonly http = {
    request: (
      method: "GET" | "POST",
      path: string,
      kind: RequestKind,
      init: { headers?: Record<string, string>; body?: string } = {},
    ): Promise<HttpReply> => {
      this.calls.push({ method, path, kind, headers: init.headers ?? {}, body: init.body });
      const next = this.routes.get(`${method} ${path}`)?.shift();
      if (next === undefined) return Promise.reject(new Error("the test queued no reply"));
      if (next instanceof Error) return Promise.reject(next);
      const headers = new Headers();
      for (const [name, value] of next.headers ?? []) headers.append(name, value);
      return Promise.resolve({ status: next.status, headers, text: next.text ?? "" });
    },
    record: (kind: RequestKind, result: string): void => {
      this.records.push(`${kind}/${result}`);
    },
    stopForChallenge: (): void => {
      this.stops += 1;
    },
    challengeBlocked: (): boolean => this.challenged,
  };

  count(method: string, path: string): number {
    return this.calls.filter((c) => c.method === method && c.path === path).length;
  }

  last(method: string, path: string): Call {
    const call = this.calls.filter((c) => c.method === method && c.path === path).at(-1);
    if (!call) throw new Error("no such call");
    return call;
  }
}

let root: string;
let stateDir: string;
let clock: { t: number };

beforeEach(async () => {
  root = await mkdtemp(join(tmpdir(), "mapgenie-account-"));
  stateDir = join(root, "mapgenie");
  clock = { t: T0 };
});

afterEach(async () => {
  await rm(root, { recursive: true, force: true });
});

const sessionFile = (): string => join(stateDir, "session.json");
const blockFile = (): string => join(stateDir, "signin-block.json");
const signInFile = (): string => join(stateDir, "signin.json");

async function saveSession(cookies: Record<string, string> = OLD): Promise<void> {
  await mkdir(stateDir, { recursive: true });
  await writeFile(sessionFile(), JSON.stringify(cookies));
}

async function savedSession(): Promise<Record<string, string>> {
  return JSON.parse(await readFile(sessionFile(), "utf8")) as Record<string, string>;
}

async function exists(file: string): Promise<boolean> {
  return stat(file).then(
    () => true,
    () => false,
  );
}

interface Made {
  account: MapGenieAccount;
  log: ReturnType<typeof vi.fn>;
  redactor: Redactor;
}

async function make(
  site: Site,
  opts: { password?: string; http?: Site["http"] | MapGenieHttp } = {},
): Promise<Made> {
  const log = vi.fn();
  const redactor = new Redactor();
  const account = new MapGenieAccount({
    http: opts.http ?? site.http,
    email: EMAIL,
    password: opts.password ?? PASSWORD,
    stateDir,
    redactor,
    now: () => clock.t,
    log,
  });
  await account.load();
  return { account, log, redactor };
}

async function signInCause(p: Promise<unknown>): Promise<SignInCause | "none"> {
  try {
    await p;
  } catch (err) {
    if (err instanceof MapGenieSignInError) return err.signInCause;
    throw err;
  }
  return "none";
}

/** Each way a secret could appear in text. Written apart from the Redactor, which it checks. */
function variants(secret: string): string[] {
  const out = new Set([
    secret,
    encodeURIComponent(secret),
    new URLSearchParams({ k: secret }).toString().slice(2),
    JSON.stringify(secret).slice(1, -1),
    secret.trim().split(/\s+/).join(" "),
  ]);
  try {
    out.add(decodeURIComponent(secret));
  } catch {
    // Not URL-encoded.
  }
  return [...out].filter((v) => v.length >= 3);
}

function expectNoSecret(text: string, secrets: string[]): void {
  for (const secret of secrets) {
    for (const variant of variants(secret)) {
      // Not `expect(text).not.toContain`: a failure would print the secret's neighbours only.
      expect(text.includes(variant), `a secret (${secret.slice(0, 5)}…) is in the text`).toBe(
        false,
      );
    }
  }
}

const FASTLY_CHALLENGE =
  '<html><head><title>Client Challenge</title></head><body><script src="/_fs-ch-AbC123/script.js"></script></body></html>';

describe("Redactor", () => {
  it("blanks a value in every form it is remembered in", () => {
    const r = new Redactor();
    r.remember("a b&c");
    expect(r.redact("x a+b%26c y")).toBe("x [redacted] y");
    expect(r.redact("x a b&c y")).toBe("x [redacted] y");
    expect(r.redact("x a%20b%26c y")).toBe("x [redacted] y");
  });

  it("blanks the decoded, JSON-escaped and whitespace-collapsed forms", () => {
    const r = new Redactor();
    r.remember("abc%3D", 'say "hi"\\now', "  two   wide  spaces ");
    expect(r.redact("t=abc= u")).toBe("t=[redacted] u");
    expect(r.redact('{"p":"say \\"hi\\"\\\\now"}')).toBe('{"p":"[redacted]"}');
    expect(r.redact("[two wide spaces]")).toBe("[[redacted]]");
  });

  it("replaces the longest form first and ignores short or missing values", () => {
    const r = new Redactor();
    r.remember("secret", "secret-and-more", "ab", "", null, undefined);
    expect(r.redact("secret-and-more ab secret")).toBe("[redacted] ab [redacted]");
  });

  it("is not thrown by a value that is not valid URL encoding", () => {
    const r = new Redactor();
    r.remember("100%zz");
    expect(r.redact("at 100%zz now")).toBe("at [redacted] now");
  });
});

describe("Redactor: rotating values", () => {
  const rotating = (i: number): string => `ROTATINGvalue-${String(i).padStart(6, "0")}%3D`;

  it("keeps the 64 most recent of 10,000 and stays fast", () => {
    const r = new Redactor();
    r.remember(EMAIL, PASSWORD);
    for (let i = 0; i < 10_000; i += 1) r.rememberRotating(rotating(i));

    expect(r.redact(`<${rotating(0)}>`)).toBe(`<${rotating(0)}>`);
    expect(r.redact(`<${rotating(9935)}>`)).toBe(`<${rotating(9935)}>`);
    for (let i = 9936; i < 10_000; i += 1) {
      expect(r.redact(`<${rotating(i)}>`)).toBe("<[redacted]>");
      expect(r.redact(`<${decodeURIComponent(rotating(i))}>`)).toBe("<[redacted]>");
    }

    const line = `mapgenie ${"lorem ipsum dolor sit amet ".repeat(40)}`.slice(0, 1024);
    r.redact(line);
    const started = performance.now();
    expect(r.redact(line)).toBe(line);
    expect(performance.now() - started).toBeLessThan(50);
  });

  it("stops redacting an evicted value, and never a permanent one", () => {
    const r = new Redactor();
    r.remember(EMAIL, PASSWORD, TOKEN);
    r.rememberRotating("FIRSTrotating-value-000");
    expect(r.redact("a FIRSTrotating-value-000 b")).toBe("a [redacted] b");

    for (let i = 0; i < 64; i += 1) r.rememberRotating(rotating(i));

    expect(r.redact("a FIRSTrotating-value-000 b")).toBe("a FIRSTrotating-value-000 b");
    expect(r.redact(`${EMAIL}|${PASSWORD}|${TOKEN}`)).toBe("[redacted]|[redacted]|[redacted]");
    expect(r.redact(new URLSearchParams({ p: PASSWORD }).toString())).toBe("p=[redacted]");
  });

  it("keeps a value that is remembered again", () => {
    const r = new Redactor();
    r.rememberRotating("KEPTrotating-value-111");
    for (let i = 0; i < 200; i += 1) {
      r.rememberRotating(rotating(i));
      r.rememberRotating("KEPTrotating-value-111");
    }
    expect(r.redact("<KEPTrotating-value-111>")).toBe("<[redacted]>");
  });

  it("a rotating value never evicts or unlearns a permanent one", () => {
    const r = new Redactor();
    r.remember("BOTHkinds-value-222");
    r.rememberRotating("BOTHkinds-value-222");
    for (let i = 0; i < 100; i += 1) r.rememberRotating(rotating(i));
    expect(r.redact("<BOTHkinds-value-222>")).toBe("<[redacted]>");
  });

  it("does not match inside its own replacement, and blanks overlapping values whole", () => {
    const r = new Redactor();
    r.remember("redacted", "dac", "abcdef", "defghi");
    expect(r.redact("x abcdef y")).toBe("x [redacted] y");
    expect(r.redact("x abcdefghi y")).toBe("x [redacted] y");
    expect(r.redact("dac redacted")).toBe("[redacted] [redacted]");
  });
});

describe("MapGenieAccount: the user read", () => {
  it("reuses a saved session without signing in", async () => {
    await saveSession();
    const site = new Site().on("GET", API, OK);
    const { account } = await make(site);

    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);

    expect(site.calls).toHaveLength(1);
    const call = site.last("GET", API);
    expect(call.kind).toBe("user");
    expect(call.headers).toEqual({
      Accept: "application/json",
      "X-Requested-With": "XMLHttpRequest",
      "X-XSRF-TOKEN": decodeURIComponent(OLD_XSRF),
      Referer: REFERER,
      Cookie: `laravel_session=${OLD_SESSION}; XSRF-TOKEN=${OLD_XSRF}`,
    });
    expect(site.records).toEqual(["user/ok"]);
  });

  it("signs in first when there is no session", async () => {
    const site = new Site().signIn().on("GET", API, OK);
    const { account } = await make(site);

    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);

    expect(site.calls.map((c) => `${c.method} ${c.path} ${c.kind}`)).toEqual([
      "GET /login login",
      "POST /login login",
      `GET ${API} user`,
    ]);
    expect(site.records).toEqual(["login/ok", "login/ok", "user/ok"]);
    expect(site.last("GET", "/login").headers.Cookie).toBeUndefined();
    const post = site.last("POST", "/login");
    expect(post.headers).toEqual({
      "Content-Type": "application/x-www-form-urlencoded",
      Origin: "https://mapgenie.io",
      Referer: "https://mapgenie.io/login",
      Cookie: `XSRF-TOKEN=${GUEST_XSRF}; laravel_session=${GUEST_SESSION}`,
    });
    expect(site.last("GET", API).headers.Cookie).toBe(
      `XSRF-TOKEN=${XSRF}; laravel_session=${SESSION}; ${REMEMBER_NAME}=${REMEMBER}`,
    );
    expect(await savedSession()).toEqual({
      "XSRF-TOKEN": XSRF,
      laravel_session: SESSION,
      [REMEMBER_NAME]: REMEMBER,
    });
  });

  it.each<[string, Reply]>([
    ["401", UNAUTHORIZED],
    ["419", { status: 419, text: '{"message":"CSRF token mismatch."}' }],
    ["302 to /login", TO_LOGIN],
    ["HTML 200", { status: 200, text: "<!DOCTYPE html><html><body>Sign in</body></html>" }],
  ])("signs in once on a %s and retries", async (_name, rejection) => {
    await saveSession();
    const site = new Site().on("GET", API, rejection, OK).signIn();
    const { account } = await make(site);

    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);

    expect(site.count("GET", "/login")).toBe(1);
    expect(site.count("POST", "/login")).toBe(1);
    expect(site.count("GET", API)).toBe(2);
    expect(site.records).toEqual(["user/rejected", "login/ok", "login/ok", "user/ok"]);
    const form = new URLSearchParams(site.last("POST", "/login").body);
    expect([...form.keys()]).toEqual(["_token", "email", "password", "remember"]);
    expect(form.get("_token")).toBe(TOKEN);
    expect(form.get("email")).toBe(EMAIL);
    expect(form.get("password")).toBe(PASSWORD);
    expect(form.get("remember")).toBe("on");
    // The stale session is not sent with the sign-in, and the retry carries the new one.
    expect(site.last("GET", "/login").headers.Cookie).toBeUndefined();
    expect(site.last("GET", API).headers.Cookie).toContain(`laravel_session=${SESSION}`);
    expect(site.last("GET", API).headers.Cookie).not.toContain(OLD_SESSION);
  });

  it("sends the XSRF cookie URL-decoded", async () => {
    await saveSession({ "XSRF-TOKEN": "abc%3D", laravel_session: OLD_SESSION });
    const site = new Site().on("GET", API, OK);
    const { account } = await make(site);

    await account.userMapData(1100, REFERER);

    expect(site.last("GET", API).headers["X-XSRF-TOKEN"]).toBe("abc=");
  });

  it("blocks after a second rejection", async () => {
    await saveSession();
    const site = new Site().on("GET", API, UNAUTHORIZED, UNAUTHORIZED).signIn();
    const { account } = await make(site);

    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("rejected after sign-in");

    expect(site.count("POST", "/login")).toBe(1);
    expect(site.count("GET", API)).toBe(2);
    expect(account.signInBlocked()).toBe(true);
    expect(site.records).toEqual(["user/rejected", "login/ok", "login/ok", "user/rejected"]);
    expect(site.stops).toBe(0);

    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.calls).toHaveLength(4);
  });

  it("throws the status of any other reply, without signing in", async () => {
    await saveSession();
    const site = new Site().on("GET", API, { status: 404, text: "{}" });
    const { account } = await make(site);

    const err = await account.userMapData(1100, REFERER).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(MapGenieHttpError);
    expect((err as MapGenieHttpError).status).toBe(404);
    expect(site.calls).toHaveLength(1);
    expect(site.records).toEqual(["user/error"]);
    expect(account.signInBlocked()).toBe(false);
  });

  it("a redirect elsewhere is an error, not a rejected session", async () => {
    await saveSession();
    const site = new Site().on("GET", API, {
      status: 302,
      headers: [["Location", "https://mapgenie.io/upgrade"]],
    });
    const { account } = await make(site);

    await expect(account.userMapData(1100, REFERER)).rejects.toBeInstanceOf(MapGenieHttpError);
    expect(site.calls).toHaveLength(1);
    expect(site.records).toEqual(["user/error"]);
  });

  it.each([
    ["an array", "[1,2]"],
    ["null", "null"],
    ["a number", "7"],
    ["nothing", ""],
  ])("JSON that is %s is a shape error, not a rejected session", async (_name, text) => {
    await saveSession();
    const site = new Site().on("GET", API, { status: 200, text });
    const { account } = await make(site);

    await expect(account.userMapData(1100, REFERER)).rejects.toBeInstanceOf(MapGenieShapeError);
    expect(site.calls).toHaveLength(1);
    expect(site.records).toEqual(["user/error"]);
  });

  it("passes on an error the HTTP layer threw, counting nothing more", async () => {
    await saveSession();
    const site = new Site().on(
      "GET",
      API,
      new MapGenieHttpError(503),
      new MapGenieBlocked("budget"),
    );
    const { account } = await make(site);

    await expect(account.userMapData(1100, REFERER)).rejects.toBeInstanceOf(MapGenieHttpError);
    await expect(account.userMapData(1100, REFERER)).rejects.toBeInstanceOf(MapGenieBlocked);
    expect(site.records).toEqual([]);
    expect(account.signInBlocked()).toBe(false);
  });

  it("runs one read at a time, so two callers share one sign-in", async () => {
    const site = new Site().signIn().on("GET", API, OK, OK);
    const { account } = await make(site);

    await Promise.all([account.userMapData(1100, REFERER), account.userMapData(1100, REFERER)]);

    expect(site.count("POST", "/login")).toBe(1);
    expect(site.count("GET", API)).toBe(2);
  });
});

describe("MapGenieAccount: a failed sign-in", () => {
  it.each<[string, Reply, SignInCause, number]>([
    ["a 302 to /login", TO_LOGIN, "wrong email or password", 0],
    [
      "a login page with a password input and a recaptcha script",
      { status: 200, text: LOGIN_PAGE },
      "wrong email or password",
      0,
    ],
    ["a 422 with the form again", { status: 422, text: LOGIN_PAGE }, "wrong email or password", 0],
    [
      "a 302 to /two-factor-challenge",
      { status: 302, headers: [["Location", "https://mapgenie.io/two-factor-challenge"]] },
      "challenge or CAPTCHA",
      1,
    ],
    [
      "a challenge page",
      { status: 200, text: "<html><title>Just a moment...</title></html>" },
      "challenge or CAPTCHA",
      1,
    ],
    ["a 500 page with neither", { status: 500, text: "<html>Server Error</html>" }, "HTTP 500", 0],
    ["a 302 with no Location", { status: 302 }, "HTTP 302", 0],
    ["a 200 page with no form", { status: 200, text: "<html>Welcome</html>" }, "no login token", 0],
  ])("%s is one attempt and blocks", async (_name, reply, cause, stops) => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", reply);
    const { account } = await make(site);

    const err = await account.userMapData(1100, REFERER).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(MapGenieSignInError);
    expect((err as MapGenieSignInError).signInCause).toBe(cause);
    expect((err as Error).message).toBe(`Map Genie sign-in failed: ${cause}`);
    expect(site.stops).toBe(stops);
    expect(site.records).toEqual(["login/ok", "login/rejected"]);
    expect(account.signInBlocked()).toBe(true);
    expect(await exists(sessionFile())).toBe(false);

    // Nothing more goes out, from this instance or from the next.
    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    const again = await make(site);
    expect(again.account.signInBlocked()).toBe(true);
    expect(await signInCause(again.account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.calls).toHaveLength(2);
    expect(site.count("POST", "/login")).toBe(1);
  });

  it.each<[string, Reply, SignInCause, string, number]>([
    [
      "has no token",
      { status: 200, text: LOGIN_PAGE_NO_TOKEN },
      "no login token",
      "login/rejected",
      0,
    ],
    [
      "is a challenge page",
      { status: 200, text: "<html><div class='cf-turnstile'></div></html>" },
      "challenge or CAPTCHA",
      "login/rejected",
      1,
    ],
    [
      "is a Fastly client challenge",
      { status: 200, text: FASTLY_CHALLENGE },
      "challenge or CAPTCHA",
      "login/rejected",
      1,
    ],
    ["is a 404", { status: 404, text: "<html>Not Found</html>" }, "HTTP 404", "login/error", 0],
  ])("a login page that %s blocks without posting", async (_name, reply, cause, record, stops) => {
    const site = new Site().on("GET", "/login", reply);
    const { account } = await make(site);

    expect(await signInCause(account.userMapData(1100, REFERER))).toBe(cause);

    expect(site.calls).toHaveLength(1);
    expect(site.records).toEqual([record]);
    expect(site.stops).toBe(stops);
    expect(account.signInBlocked()).toBe(true);
  });

  it.each<[string, Error, SignInCause]>([
    ["a 5xx", new MapGenieHttpError(502), "HTTP 502"],
    ["a challenge", new MapGenieBlocked("challenge"), "challenge or CAPTCHA"],
  ])(
    "%s thrown by the HTTP layer blocks and is not counted again",
    async (_name, thrown, cause) => {
      const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", thrown);
      const { account } = await make(site);

      expect(await signInCause(account.userMapData(1100, REFERER))).toBe(cause);

      // The layer counted its own error, and stopped for its own challenge.
      expect(site.records).toEqual(["login/ok"]);
      expect(site.stops).toBe(0);
      expect(account.signInBlocked()).toBe(true);
    },
  );

  it("an active challenge block stops a sign-in before it starts, with no sign-in block", async () => {
    const site = new Site().signIn().on("GET", API, OK);
    site.challenged = true;
    const { account } = await make(site);

    const err = await account.userMapData(1100, REFERER).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(MapGenieBlocked);
    expect((err as MapGenieBlocked).reason).toBe("challenge");
    expect(site.calls).toHaveLength(0);
    expect(site.records).toEqual([]);
    expect(site.stops).toBe(0);
    expect(account.signInBlocked()).toBe(false);
    expect(await exists(blockFile())).toBe(false);

    // Once the challenge block is over, the same account signs in.
    site.challenged = false;
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(site.count("POST", "/login")).toBe(1);
  });

  it("an active challenge block leaves a saved session alone", async () => {
    await saveSession();
    const site = new Site().on("GET", API, new MapGenieBlocked("challenge"), OK);
    site.challenged = true;
    const { account } = await make(site);

    await expect(account.userMapData(1100, REFERER)).rejects.toBeInstanceOf(MapGenieBlocked);
    expect(account.signInBlocked()).toBe(false);

    site.challenged = false;
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(site.last("GET", API).headers.Cookie).toContain(OLD_SESSION);
    expect(site.count("POST", "/login")).toBe(0);
  });

  it("a 429 on POST /login blocks through the real MapGenieHttp", async () => {
    const replies: Reply[] = [LOGIN_GET, { status: 429, text: "Too Many Requests" }];
    const fetchFn = vi.fn<typeof fetch>(() => {
      const next = replies.shift();
      if (next === undefined || next instanceof Error) return Promise.reject(new Error("no reply"));
      const headers = new Headers();
      for (const [name, value] of next.headers ?? []) headers.append(name, value);
      return Promise.resolve(new Response(next.text ?? "", { status: next.status, headers }));
    });
    const realHttp = async (): Promise<MapGenieHttp> => {
      const http = new MapGenieHttp({
        stateDir,
        dailyBudget: 400,
        fetch: fetchFn,
        now: () => clock.t,
        sleep: (ms) => {
          clock.t += ms;
          return Promise.resolve();
        },
      });
      await http.load();
      return http;
    };
    const http = await realHttp();
    const { account } = await make(new Site(), { http });

    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("HTTP 429");

    expect(account.signInBlocked()).toBe(true);
    expect(fetchFn).toHaveBeenCalledTimes(2);
    const counted = (result: string): number | undefined =>
      http.counters().find((c) => c.kind === "login" && c.result === result)?.value;
    expect(counted("ok")).toBe(1);
    expect(counted("error")).toBe(1);
    expect(counted("rejected")).toBe(0);
    await http.settled();

    // A restart an hour later: the request backoff is over, the sign-in block is not.
    clock.t += HOUR;
    const later = await make(new Site(), { http: await realHttp() });
    expect(later.account.signInBlocked()).toBe(true);
    expect(await signInCause(later.account.userMapData(1100, REFERER))).toBe("blocked");
    expect(fetchFn).toHaveBeenCalledTimes(2);
  });

  it.each<[string, Error]>([
    ["a network failure", new MapGenieHttpError(null)],
    ["a spent budget", new MapGenieBlocked("budget")],
    ["a request backoff", new MapGenieBlocked("backoff")],
  ])("%s during sign-in does not block", async (_name, thrown) => {
    await saveSession();
    const site = new Site()
      .on("GET", API, UNAUTHORIZED, OK)
      .on("GET", "/login", LOGIN_GET, LOGIN_GET)
      .on("POST", "/login", thrown, LOGIN_OK);
    const { account } = await make(site);

    const err = await account.userMapData(1100, REFERER).catch((e: unknown) => e);

    expect(err).toBe(thrown);
    expect(account.signInBlocked()).toBe(false);
    expect(await exists(blockFile())).toBe(false);
    expect(site.records).toEqual(["user/rejected", "login/ok"]);

    // The next sign-in comes no sooner than an hour after that one, and asks nothing till then.
    clock.t += HOUR - 1;
    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.calls).toHaveLength(3);
    expect(await exists(blockFile())).toBe(false);

    // Then the next read tries again, with a sign-in and none of the guest cookies.
    clock.t += 1;
    expect(account.signInBlocked()).toBe(false);
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(site.count("POST", "/login")).toBe(2);
    expect(site.calls[3]?.headers.Cookie).toBeUndefined();
  });

  it("the block lasts 24 h", async () => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", TO_LOGIN);
    const { account } = await make(site);
    await signInCause(account.userMapData(1100, REFERER));
    expect(site.calls).toHaveLength(2);

    clock.t = T0 + DAY - 60_000;
    expect(account.signInBlocked()).toBe(true);
    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.calls).toHaveLength(2);

    clock.t = T0 + DAY;
    site.signIn().on("GET", API, OK);
    expect(account.signInBlocked()).toBe(false);
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(site.count("POST", "/login")).toBe(2);
  });

  it("changing the credentials ends the block", async () => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", TO_LOGIN);
    const first = await make(site);
    await signInCause(first.account.userMapData(1100, REFERER));

    const same = await make(site);
    expect(same.account.signInBlocked()).toBe(true);

    site.signIn().on("GET", API, OK);
    const changed = await make(site, { password: "an0ther-invented-passphrase" });
    expect(changed.account.signInBlocked()).toBe(false);
    // The day's block is gone at once; the hour between any two sign-ins still applies.
    clock.t += HOUR;
    expect(await changed.account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(new URLSearchParams(site.last("POST", "/login").body).get("password")).toBe(
      "an0ther-invented-passphrase",
    );
  });

  it("the block file holds no secret", async () => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", TO_LOGIN);
    const { account } = await make(site);
    await signInCause(account.userMapData(1100, REFERER));

    const text = await readFile(blockFile(), "utf8");
    expectNoSecret(text, [EMAIL, PASSWORD, TOKEN, GUEST_SESSION, GUEST_XSRF]);
    const data = JSON.parse(text) as Record<string, unknown>;
    expect(Object.keys(data).sort()).toEqual(["at", "cause", "fingerprint", "salt"]);
    expect(data.at).toBe(T0);
    expect(data.cause).toBe("wrong email or password");
    expect(data.salt).toMatch(/^[0-9a-f]{32}$/);
    expect(data.fingerprint).toMatch(/^[0-9a-f]{64}$/);
    expect((await stat(blockFile())).mode & 0o777).toBe(0o600);
    expect((await stat(stateDir)).mode & 0o777).toBe(0o700);
  });

  it("each block has its own salt", async () => {
    const site = new Site()
      .on("GET", "/login", LOGIN_GET, LOGIN_GET)
      .on("POST", "/login", TO_LOGIN, TO_LOGIN);
    const { account } = await make(site);
    await signInCause(account.userMapData(1100, REFERER));
    const one = JSON.parse(await readFile(blockFile(), "utf8")) as Record<string, string>;
    clock.t += DAY;
    await signInCause(account.userMapData(1100, REFERER));
    const two = JSON.parse(await readFile(blockFile(), "utf8")) as Record<string, string>;

    expect(two.salt).not.toBe(one.salt);
    expect(two.fingerprint).not.toBe(one.fingerprint);
  });

  it("a successful sign-in clears the block", async () => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", TO_LOGIN);
    const { account } = await make(site);
    await signInCause(account.userMapData(1100, REFERER));
    expect(await exists(blockFile())).toBe(true);

    clock.t += DAY;
    site.signIn().on("GET", API, OK);
    await account.userMapData(1100, REFERER);

    expect(await exists(blockFile())).toBe(false);
    expect(account.signInBlocked()).toBe(false);
    expect((await make(site)).account.signInBlocked()).toBe(false);
  });

  it.each([
    ["not JSON", "{ nope"],
    ["missing its fingerprint", JSON.stringify({ at: T0, cause: "HTTP 500" })],
    ["an array", "[]"],
  ])("a block file that is %s blocks for a day", async (_name, text) => {
    await saveSession();
    await writeFile(blockFile(), text);
    const site = new Site();
    const { account } = await make(site);

    expect(account.signInBlocked()).toBe(true);
    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.calls).toHaveLength(0);

    // The day is counted once, not from every restart.
    clock.t += DAY - 1;
    expect((await make(site)).account.signInBlocked()).toBe(true);
    clock.t += 1;
    expect((await make(site)).account.signInBlocked()).toBe(false);
  });

  it("a block dated in the future does not outlast a day", async () => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", TO_LOGIN);
    clock.t = T0 + 30 * DAY;
    await signInCause((await make(site)).account.userMapData(1100, REFERER));

    clock.t = T0;
    const { account } = await make(site);
    expect(account.signInBlocked()).toBe(true);
    clock.t = T0 + DAY;
    expect(account.signInBlocked()).toBe(false);
  });

  it("answers signInBlocked without hashing again", async () => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", TO_LOGIN);
    await signInCause((await make(site)).account.userMapData(1100, REFERER));
    const { account } = await make(site);

    const started = performance.now();
    for (let i = 0; i < 2000; i += 1) expect(account.signInBlocked()).toBe(true);
    // 2000 scrypt runs would take minutes.
    expect(performance.now() - started).toBeLessThan(2000);
  });
});

describe("MapGenieAccount: one sign-in an hour", () => {
  const POLL = 300_000;

  it("a successful sign-in and the reads after it do not count as blocked", async () => {
    const site = new Site().signIn().on("GET", API, OK, OK, OK);
    const { account } = await make(site);

    for (let i = 0; i < 3; i += 1) {
      expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
      expect(account.signInBlocked()).toBe(false);
      clock.t += POLL;
    }
    expect(site.count("POST", "/login")).toBe(1);
    expect((await make(site)).account.signInBlocked()).toBe(false);
  });

  it("a session accepted at sign-in and rejected by the next poll is not signed in again within the hour", async () => {
    const site = new Site().signIn().on("GET", API, OK, UNAUTHORIZED);
    const { account, log } = await make(site);
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);

    // The next poll: the session is rejected, and no sign-in is sent.
    clock.t = T0 + POLL;
    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.count("GET", "/login")).toBe(1);
    expect(site.count("POST", "/login")).toBe(1);
    expect(account.signInBlocked()).toBe(true);
    expect(await exists(blockFile())).toBe(false);

    // Every poll of the rest of the hour: nothing at all is asked.
    const asked = site.calls.length;
    for (clock.t = T0 + 2 * POLL; clock.t < T0 + HOUR; clock.t += POLL) {
      expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
      expect(account.signInBlocked()).toBe(true);
    }
    clock.t = T0 + HOUR - 1;
    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.calls).toHaveLength(asked);
    expect(log.mock.calls.filter(([line]) => String(line).includes("held off"))).toHaveLength(1);

    // After the hour: one more sign-in, and the read it was for.
    clock.t = T0 + HOUR;
    expect(account.signInBlocked()).toBe(false);
    site.on("GET", API, UNAUTHORIZED, OK).signIn();
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(site.count("POST", "/login")).toBe(2);
    expect(account.signInBlocked()).toBe(false);
  });

  it("a session that never sticks costs one sign-in an hour", async () => {
    const site = new Site().signIn().on("GET", API, OK);
    const { account } = await make(site);
    await account.userMapData(1100, REFERER);

    // Six hours of polls, every one of them answered with a rejection when it is asked at all.
    // Each sign-in is accepted and the read right after it is not.
    let blocks = 0;
    for (clock.t = T0 + POLL; clock.t <= T0 + 6 * HOUR; clock.t += POLL) {
      site.on("GET", API, UNAUTHORIZED, UNAUTHORIZED);
      if (site.count("GET", "/login") === site.count("POST", "/login")) site.signIn();
      const cause = await signInCause(account.userMapData(1100, REFERER));
      if (cause === "rejected after sign-in") blocks += 1;
    }
    // The first re-sign-in an hour after the first is rejected at once: the day's block.
    expect(blocks).toBe(1);
    expect(site.count("POST", "/login")).toBe(2);
    expect(account.signInBlocked()).toBe(true);
  });

  it.each<[string, Error]>([
    ["times out", new MapGenieHttpError(null)],
    ["is refused by the HTTP layer", new MapGenieBlocked("backoff")],
  ])("a POST /login that %s is not sent again within the hour", async (_name, thrown) => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", thrown);
    const { account } = await make(site);

    expect(await account.userMapData(1100, REFERER).catch((e: unknown) => e)).toBe(thrown);
    expect(account.signInBlocked()).toBe(false);
    expect(site.calls).toHaveLength(2);

    for (clock.t = T0 + POLL; clock.t < T0 + HOUR; clock.t += POLL) {
      expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
      expect(account.signInBlocked()).toBe(true);
    }
    expect(site.calls).toHaveLength(2);
    expect(await exists(blockFile())).toBe(false);

    clock.t = T0 + HOUR;
    site.signIn().on("GET", API, OK);
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(site.count("POST", "/login")).toBe(2);
  });

  it("a login page that fails before the credentials are sent starts no hour", async () => {
    const site = new Site().on("GET", "/login", new MapGenieHttpError(null));
    const { account } = await make(site);
    await account.userMapData(1100, REFERER).catch(() => undefined);
    expect(await exists(signInFile())).toBe(false);

    clock.t += POLL;
    site.signIn().on("GET", API, OK);
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
  });

  it("the hour holds across a restart", async () => {
    const site = new Site()
      .on("GET", "/login", LOGIN_GET)
      .on("POST", "/login", new MapGenieHttpError(null));
    await (await make(site)).account.userMapData(1100, REFERER).catch(() => undefined);

    clock.t = T0 + POLL;
    const { account } = await make(site);
    expect(account.signInBlocked()).toBe(false);
    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(account.signInBlocked()).toBe(true);
    expect(site.calls).toHaveLength(2);

    clock.t = T0 + HOUR;
    const later = await make(site);
    site.signIn().on("GET", API, OK);
    expect(await later.account.userMapData(1100, REFERER)).toEqual(USER_DATA);
  });

  it("the hour holds for a saved session rejected after a restart", async () => {
    const site = new Site().signIn().on("GET", API, OK);
    await (await make(site)).account.userMapData(1100, REFERER);

    clock.t = T0 + POLL;
    const { account } = await make(site);
    site.on("GET", API, UNAUTHORIZED);
    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.count("POST", "/login")).toBe(1);
    expect(account.signInBlocked()).toBe(true);
  });

  it("the sign-in time is saved before the credentials go out, privately, with no secret", async () => {
    let onDisk: string | null = null;
    const site = new Site().signIn().on("GET", API, OK);
    const request = site.http.request;
    site.http.request = async (method, path, kind, init) => {
      if (method === "POST") onDisk = await readFile(signInFile(), "utf8").catch(() => null);
      return request(method, path, kind, init);
    };
    const { account } = await make(site);
    await account.userMapData(1100, REFERER);

    expect(JSON.parse(onDisk ?? "null")).toEqual({ lastSignInAt: T0 });
    expect((await stat(signInFile())).mode & 0o777).toBe(0o600);
    expectNoSecret(await readFile(signInFile(), "utf8"), [EMAIL, PASSWORD, TOKEN, SESSION, XSRF]);
  });

  it.each([
    ["not JSON", "{ nope"],
    ["without a time", "{}"],
    ["dated in the future", JSON.stringify({ lastSignInAt: T0 + 30 * DAY })],
  ])("a sign-in file that is %s holds sign-in off for an hour, no longer", async (_name, text) => {
    await mkdir(stateDir, { recursive: true });
    await writeFile(signInFile(), text);
    const site = new Site();
    const { account } = await make(site);

    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("blocked");
    expect(site.calls).toHaveLength(0);
    clock.t = T0 + HOUR;
    site.signIn().on("GET", API, OK);
    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
  });
});

describe("MapGenieAccount: a block drops the saved session", () => {
  it("a session rejected after sign-in leaves no cookies on disk", async () => {
    await saveSession();
    const site = new Site().on("GET", API, UNAUTHORIZED, UNAUTHORIZED).signIn();
    const { account } = await make(site);

    expect(await signInCause(account.userMapData(1100, REFERER))).toBe("rejected after sign-in");
    expect(await exists(blockFile())).toBe(true);
    expect(await exists(sessionFile())).toBe(false);
  });

  it("a failed sign-in removes the old session, so new credentials never send its cookies", async () => {
    await saveSession();
    const site = new Site()
      .on("GET", API, UNAUTHORIZED)
      .on("GET", "/login", LOGIN_GET)
      .on("POST", "/login", TO_LOGIN);
    const first = await make(site);
    expect(await signInCause(first.account.userMapData(1100, REFERER))).toBe(
      "wrong email or password",
    );
    expect(await exists(sessionFile())).toBe(false);

    // Another password, an hour on: a sign-in comes first, and nothing carries the old cookies.
    clock.t += HOUR;
    site.signIn().on("GET", API, OK);
    const changed = await make(site, { password: "an0ther-invented-passphrase" });
    const before = site.calls.length;
    expect(await changed.account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    const after = site.calls.slice(before);
    expect(after.map((c) => `${c.method} ${c.path}`)).toEqual([
      "GET /login",
      "POST /login",
      `GET ${API}`,
    ]);
    for (const call of after) {
      expect(call.headers.Cookie ?? "").not.toContain(OLD_SESSION);
      expect(call.headers.Cookie ?? "").not.toContain(OLD_XSRF);
    }
  });
});

describe("redactingLog", () => {
  it("redacts the line and every string value, leaves numbers, and is idempotent", () => {
    const redactor = new Redactor();
    redactor.remember(EMAIL, TOKEN);
    const sink = vi.fn();
    const once = redactingLog(redactor, sink);
    const twice = redactingLog(redactor, once);

    twice(`line with ${TOKEN}`, { game: "example-quest", note: `for ${EMAIL}`, maps: 3 });
    twice(`plain ${EMAIL}`);
    once(`line with ${TOKEN}`, { game: "example-quest", note: `for ${EMAIL}`, maps: 3 });

    const first = [
      "line with [redacted]",
      { game: "example-quest", note: "for [redacted]", maps: 3 },
    ];
    expect(sink.mock.calls).toEqual([first, ["plain [redacted]"], first]);
  });
});

describe("MapGenieAccount: the cookie jar", () => {
  it("absorbs a refreshed session cookie without signing in", async () => {
    await saveSession();
    const site = new Site().on(
      "GET",
      API,
      { status: 200, headers: [setCookie("laravel_session", NEW_SESSION)], text: USER_JSON },
      OK,
    );
    const { account } = await make(site);

    await account.userMapData(1100, REFERER);
    expect(await savedSession()).toEqual({ ...OLD, laravel_session: NEW_SESSION });

    await account.userMapData(1100, REFERER);
    expect(site.last("GET", API).headers.Cookie).toBe(
      `laravel_session=${NEW_SESSION}; XSRF-TOKEN=${OLD_XSRF}`,
    );
    expect(site.count("GET", "/login")).toBe(0);
    expect(site.count("POST", "/login")).toBe(0);
  });

  it("drops expired cookies", async () => {
    await saveSession({ ...OLD, byAge: "AGEvalue-11111", byDate: "DATEvalue-22222", byWord: "x1" });
    const site = new Site().on(
      "GET",
      API,
      {
        status: 200,
        headers: [
          ["Set-Cookie", "byAge=AGEvalue-33333; Max-Age=0; path=/"],
          ["Set-Cookie", "byDate=DATEvalue-44444; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/"],
          ["Set-Cookie", "byWord=deleted; path=/"],
          ["Set-Cookie", "kept=KEPTvalue-55555; Max-Age=60; expires=Thu, 01 Jan 1970 00:00:00 GMT"],
          ["Set-Cookie", "no-equals-sign"],
          ["Set-Cookie", "=NAMELESSvalue-66666"],
        ],
        text: USER_JSON,
      },
      OK,
    );
    const { account } = await make(site);

    await account.userMapData(1100, REFERER);
    await account.userMapData(1100, REFERER);

    expect(site.last("GET", API).headers.Cookie).toBe(
      `laravel_session=${OLD_SESSION}; XSRF-TOKEN=${OLD_XSRF}; kept=KEPTvalue-55555`,
    );
    expect(await savedSession()).toEqual({ ...OLD, kept: "KEPTvalue-55555" });
  });

  it("does not rewrite the session when no cookie changed", async () => {
    await saveSession();
    const before = await readFile(sessionFile(), "utf8");
    const site = new Site().on("GET", API, {
      status: 200,
      headers: [setCookie("laravel_session", OLD_SESSION)],
      text: USER_JSON,
    });
    const { account } = await make(site);

    await account.userMapData(1100, REFERER);

    expect(await readFile(sessionFile(), "utf8")).toBe(before);
  });

  it("session file is 0600 in a 0700 directory", async () => {
    const site = new Site().signIn().on("GET", API, OK);
    const { account } = await make(site);

    await account.userMapData(1100, REFERER);

    expect((await stat(sessionFile())).mode & 0o777).toBe(0o600);
    expect((await stat(stateDir)).mode & 0o777).toBe(0o700);
  });

  it("tightens a saved session that others could read", async () => {
    await saveSession();
    const { chmod } = await import("node:fs/promises");
    await chmod(sessionFile(), 0o644);

    await make(new Site());

    expect((await stat(sessionFile())).mode & 0o777).toBe(0o600);
  });

  it.each([
    ["damaged", "{ nope"],
    ["not an object", "[1]"],
  ])("a %s session file is an empty jar", async (_name, text) => {
    await mkdir(stateDir, { recursive: true });
    await writeFile(sessionFile(), text);
    const site = new Site().signIn().on("GET", API, OK);
    const { account } = await make(site);

    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(site.count("POST", "/login")).toBe(1);
  });

  it("a read still answers when the session cannot be saved", async () => {
    await saveSession();
    const site = new Site().on("GET", API, {
      status: 200,
      headers: [setCookie("laravel_session", NEW_SESSION)],
      text: USER_JSON,
    });
    const { account, log } = await make(site);
    // A directory where the file belongs: the rename fails.
    await rm(sessionFile());
    await mkdir(sessionFile());

    expect(await account.userMapData(1100, REFERER)).toEqual(USER_DATA);
    expect(log).toHaveBeenCalledWith("mapgenie session write failed");
  });
});

describe("MapGenieAccount: secrets", () => {
  it("never leaks a secret", async () => {
    const site = new Site();
    const { account, log, redactor } = await make(site);
    const errors: unknown[] = [];
    const read = async (): Promise<void> => {
      await account.userMapData(1100, REFERER).catch((e: unknown) => errors.push(e));
    };

    // A failed sign-in, and a read while blocked.
    site.on("GET", "/login", LOGIN_GET).on("POST", "/login", { status: 422, text: LOGIN_PAGE });
    await read();
    await read();
    const blockText = await readFile(blockFile(), "utf8");
    const fingerprint = (JSON.parse(blockText) as { fingerprint: string }).fingerprint;
    // A day on: a sign-in that works.
    clock.t += DAY;
    site.signIn().on("GET", API, OK);
    await read();
    // A rejected session, signed in again (an hour on: no two sign-ins come closer).
    clock.t += HOUR;
    site.on("GET", API, UNAUTHORIZED, OK).signIn();
    await read();
    // A reply that is no use, a network failure, and a session cookie that changes.
    site.on(
      "GET",
      API,
      { status: 200, text: `["${SESSION}"]` },
      { status: 404, text: PASSWORD },
      new MapGenieHttpError(null),
      { status: 200, headers: [setCookie("laravel_session", NEW_SESSION)], text: USER_JSON },
    );
    await read();
    await read();
    await read();
    await read();
    // Rejected, signed in, rejected again: blocked.
    clock.t += HOUR;
    site
      .on("GET", API, { status: 200, text: `<html>${EMAIL} ${PASSWORD} ${XSRF}</html>` }, TO_LOGIN)
      .signIn();
    await read();
    await read();

    expect(errors).toHaveLength(7);
    expect(site.count("POST", "/login")).toBe(4);
    expect(log.mock.calls.length).toBeGreaterThan(3);

    const secrets = [
      EMAIL,
      PASSWORD,
      TOKEN,
      SESSION,
      XSRF,
      REMEMBER,
      GUEST_SESSION,
      GUEST_XSRF,
      NEW_SESSION,
      fingerprint,
    ];
    const texts: string[] = [];
    for (const [line, extra] of log.mock.calls as [string, Record<string, unknown>?][]) {
      texts.push(line, ...Object.keys(extra ?? {}), ...Object.values(extra ?? {}).map(String));
    }
    for (const err of errors) {
      expect(err).toBeInstanceOf(Error);
      const e = err as Error;
      texts.push(e.message, e.stack ?? "", String(e), JSON.stringify(e));
      expect(e.cause).toBeUndefined();
    }
    for (const text of texts) expectNoSecret(text, secrets);

    // And the redactor has been told every one of them.
    for (const secret of secrets) {
      for (const variant of variants(secret)) {
        expect(redactor.redact(`<${variant}>`), `${secret.slice(0, 5)}…`).toBe("<[redacted]>");
      }
    }
  });

  it("does not learn the value of a cookie it drops", async () => {
    await saveSession({ ...OLD, gone: "GONEvalue-77777" });
    const site = new Site().on("GET", API, {
      status: 200,
      headers: [
        ["Set-Cookie", "gone=deleted; path=/"],
        ["Set-Cookie", "flag=true; Max-Age=0"],
        ["Set-Cookie", "other=expired; expires=Thu, 01 Jan 1970 00:00:00 GMT"],
      ],
      text: USER_JSON,
    });
    const { account, redactor } = await make(site);

    await account.userMapData(1100, REFERER);

    const line = "mapgenie cookie deleted: true, expired";
    expect(redactor.redact(line)).toBe(line);
  });

  it("still redacts a long-lived cookie after many rotations of the others", async () => {
    const site = new Site().signIn();
    for (let i = 0; i < 100; i += 1) {
      site.on("GET", API, {
        status: 200,
        headers: [
          setCookie("XSRF-TOKEN", `ROTxsrf-value-${i}%3D`),
          setCookie("laravel_session", `ROTsession-value-${i}`),
        ],
        text: USER_JSON,
      });
    }
    const { account, redactor } = await make(site);

    for (let i = 0; i < 100; i += 1) await account.userMapData(1100, REFERER);

    expect(site.last("GET", API).headers.Cookie).toContain(REMEMBER);
    expect(redactor.redact(`<${REMEMBER}>`)).toBe("<[redacted]>");
    expect(redactor.redact("<ROTsession-value-99>")).toBe("<[redacted]>");
    // Long gone from the jar, and from the redactor.
    expect(redactor.redact("<ROTsession-value-0>")).toBe("<ROTsession-value-0>");
    expect(redactor.redact(`<${EMAIL}>`)).toBe("<[redacted]>");
  });

  it("passes every log line and value through the redactor", async () => {
    const site = new Site().on("GET", "/login", LOGIN_GET).on("POST", "/login", TO_LOGIN);
    const { account, log, redactor } = await make(site);
    // Stand-ins for a secret that reached a log line: the fixed text of one, and a cause.
    redactor.remember("sign-in failed", "wrong email or password");

    await signInCause(account.userMapData(1100, REFERER));

    expect(log).toHaveBeenCalledWith("mapgenie [redacted]", { cause: "[redacted]" });
  });
});
