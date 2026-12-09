import { afterEach, describe, expect, it, vi } from "vitest";
import { MapGenieCanary } from "../src/server/mapgenie-canary.js";
import { MapGenieBlocked, MapGenieHttpError, type HttpReply } from "../src/server/mapgenie-http.js";

const T0 = Date.UTC(2026, 11, 8, 22, 0, 0);
const FORM =
  '<html><title>Login</title><script src="/recaptcha.js"></script><input type="hidden" name="_token" value="made-up"><input name="password"></html>';
const FASTLY =
  '<html><head><title>Client Challenge</title></head><script src="/_fs-ch-AbC123/script.js"></script></html>';

const reply = (status: number, text: string): HttpReply => ({
  status,
  headers: new Headers(),
  text,
});

function make(outcomes: (HttpReply | Error)[], intervalMs = 21_600_000) {
  const clock = { t: T0 };
  const log = vi.fn();
  const probe = vi.fn(() => {
    const next = outcomes.shift() ?? reply(200, FORM);
    return next instanceof Error ? Promise.reject(next) : Promise.resolve(next);
  });
  const canary = new MapGenieCanary({ http: { probe }, intervalMs, now: () => clock.t, log });
  return { canary, probe, log, clock };
}

afterEach(() => {
  vi.useRealTimers();
});

describe("MapGenieCanary", () => {
  it("knows nothing before its first check", () => {
    expect(make([]).canary.snapshot()).toStrictEqual({ result: null, checkedAt: null });
  });

  it.each<[string, HttpReply | Error, "ok" | "challenge" | "error"]>([
    // The real form loads a CAPTCHA script: the form wins, as in the sign-in.
    ["the sign-in form", reply(200, FORM), "ok"],
    ["Fastly's client challenge", reply(200, FASTLY), "challenge"],
    ["a Cloudflare challenge on a 403", reply(403, "<title>Just a moment...</title>"), "challenge"],
    ["a page with neither", reply(200, "<html>Welcome</html>"), "error"],
    ["a 500", new MapGenieHttpError(500), "error"],
    ["no reply at all", new MapGenieHttpError(null), "error"],
  ])("reads %s as %s", async (_name, outcome, result) => {
    const { canary, clock } = make([outcome]);
    clock.t = T0 + 1234;
    expect(await canary.check()).toBe(result);
    expect(canary.snapshot()).toStrictEqual({ result, checkedAt: T0 + 1234 });
  });

  it("keeps the last result when the HTTP layer will not send", async () => {
    const { canary, clock } = make([reply(200, FORM), new MapGenieBlocked("budget")]);
    await canary.check();
    clock.t += 60_000;
    expect(await canary.check()).toBeNull();
    expect(canary.snapshot()).toStrictEqual({ result: "ok", checkedAt: T0 });
  });

  it("rethrows nothing it does not know", async () => {
    const { canary } = make([new TypeError("bug")]);
    expect(await canary.check()).toBe("error");
  });

  it("logs a change of result only", async () => {
    const { canary, log } = make([reply(200, FORM), reply(200, FORM), reply(200, FASTLY)]);
    await canary.check();
    await canary.check();
    await canary.check();
    expect(log.mock.calls).toStrictEqual([
      ["mapgenie canary", { result: "ok" }],
      ["mapgenie canary", { result: "challenge" }],
    ]);
  });

  it("checks a minute after start, then every interval, until stopped", async () => {
    vi.useFakeTimers();
    const { canary, probe } = make([], 3_600_000);
    canary.start();
    await vi.advanceTimersByTimeAsync(59_999);
    expect(probe).toHaveBeenCalledTimes(0);
    await vi.advanceTimersByTimeAsync(1);
    expect(probe).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(3_600_000);
    expect(probe).toHaveBeenCalledTimes(2);
    canary.stop();
    await vi.advanceTimersByTimeAsync(10 * 3_600_000);
    expect(probe).toHaveBeenCalledTimes(2);
  });

  it("does nothing when the interval is 0", async () => {
    vi.useFakeTimers();
    const { canary, probe } = make([], 0);
    canary.start();
    await vi.advanceTimersByTimeAsync(86_400_000);
    expect(probe).toHaveBeenCalledTimes(0);
  });
});
