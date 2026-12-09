import { describe, expect, it } from "vitest";
import { loadConfig } from "../src/server/config.js";

const base = {
  STEAM_API_KEY: "k",
  STEAM_ID: "76561190000000000",
  RA_API_KEY: "r",
  RA_USERNAME: "tester",
  OUTLINE_BASE_URL: "https://outline.example.test",
  OUTLINE_COLLECTION_ID: "c1",
  OUTLINE_GUIDES_PARENT_ID: "p1",
};

describe("loadConfig", () => {
  it("defaults to a closed additional RA allowlist", () => {
    expect(loadConfig(base).additionalRaGameIds).toEqual([]);
  });
  it("reads the three explicitly configured Red game IDs", () => {
    expect(
      loadConfig({ ...base, RA_ADDITIONAL_GAME_IDS: "724,16084,11632,724" }).additionalRaGameIds,
    ).toEqual(["724", "16084", "11632"]);
  });
  it.each(["0", "-1", "01", "abc", "724,,16084", "724;16084", "9007199254740992"])(
    "rejects malformed RA allowlist %s",
    (raw) => {
      expect(() => loadConfig({ ...base, RA_ADDITIONAL_GAME_IDS: raw })).toThrow(
        /RA_ADDITIONAL_GAME_IDS/,
      );
    },
  );
  it("leaves the MCP endpoint off unless a token is configured", () => {
    expect(loadConfig(base).mcpToken).toBeNull();
    expect(loadConfig({ ...base, COMPANION_MCP_TOKEN: "" }).mcpToken).toBeNull();
    expect(loadConfig({ ...base, COMPANION_MCP_TOKEN: "sample-mcp-token" }).mcpToken).toBe(
      "sample-mcp-token",
    );
  });

  it("leaves Xbox off unless a client id is configured", () => {
    expect(loadConfig(base).xboxClientId).toBeNull();
    expect(loadConfig({ ...base, XBOX_CLIENT_ID: "" }).xboxClientId).toBeNull();
    expect(loadConfig({ ...base, XBOX_CLIENT_ID: "  " }).xboxClientId).toBeNull();
    expect(loadConfig({ ...base, XBOX_CLIENT_ID: "sample-client-id" }).xboxClientId).toBe(
      "sample-client-id",
    );
  });

  it("keeps the Xbox token file in /data unless told otherwise", () => {
    expect(loadConfig(base).xboxStateDir).toBe("/data");
    expect(loadConfig({ ...base, XBOX_STATE_DIR: "/var/xbox" }).xboxStateDir).toBe("/var/xbox");
  });

  it("keeps Map Genie off by default, with its default timings and budget", () => {
    const c = loadConfig(base);
    expect(c.mapgenieEmail).toBeNull();
    expect(c.mapgeniePassword).toBeNull();
    expect(c.mapgeniePollMs).toBe(300000);
    expect(c.mapgenieFinalDelayMs).toBe(180000);
    expect(c.mapgenieDailyBudget).toBe(400);
  });

  it("reads the Map Genie timings and budget, clamping the poll interval to its floor", () => {
    const c = loadConfig({
      ...base,
      MAPGENIE_POLL_MS: "600000",
      MAPGENIE_FINAL_DELAY_MS: "1000",
      MAPGENIE_DAILY_BUDGET: "25",
    });
    expect(c.mapgeniePollMs).toBe(600000);
    expect(c.mapgenieFinalDelayMs).toBe(1000);
    expect(c.mapgenieDailyBudget).toBe(25);
    expect(loadConfig({ ...base, MAPGENIE_POLL_MS: "60000" }).mapgeniePollMs).toBe(120000);
    expect(loadConfig({ ...base, MAPGENIE_POLL_MS: "120000" }).mapgeniePollMs).toBe(120000);
  });

  it("takes Map Genie credentials only as a pair", () => {
    const email = "player.one@example.invalid";
    for (const env of [
      { MAPGENIE_EMAIL: email },
      { MAPGENIE_EMAIL: email, MAPGENIE_PASSWORD: "" },
      { MAPGENIE_PASSWORD: "sample-password" },
      { MAPGENIE_EMAIL: "   ", MAPGENIE_PASSWORD: "sample-password" },
    ]) {
      const c = loadConfig({ ...base, ...env });
      expect(c.mapgenieEmail).toBeNull();
      expect(c.mapgeniePassword).toBeNull();
    }
  });

  it("trims the Map Genie email and keeps the password exactly as given", () => {
    const c = loadConfig({
      ...base,
      MAPGENIE_EMAIL: "  player.one@example.invalid ",
      MAPGENIE_PASSWORD: "  sample password  ",
    });
    expect(c.mapgenieEmail).toBe("player.one@example.invalid");
    expect(c.mapgeniePassword).toBe("  sample password  ");
  });

  it("checks Map Genie from outside every 6 hours unless told otherwise", () => {
    expect(loadConfig(base).mapgenieCanaryMs).toBe(21_600_000);
    expect(loadConfig({ ...base, MAPGENIE_CANARY_MS: "0" }).mapgenieCanaryMs).toBe(0);
    expect(loadConfig({ ...base, MAPGENIE_CANARY_MS: "3600000" }).mapgenieCanaryMs).toBe(3_600_000);
    // At most one check every 10 minutes.
    expect(loadConfig({ ...base, MAPGENIE_CANARY_MS: "1000" }).mapgenieCanaryMs).toBe(600_000);
    expect(() => loadConfig({ ...base, MAPGENIE_CANARY_MS: "-1" })).toThrow(/MAPGENIE_CANARY_MS/);
    expect(() => loadConfig({ ...base, MAPGENIE_CANARY_MS: "soon" })).toThrow(/MAPGENIE_CANARY_MS/);
  });

  it("rejects Map Genie numbers that are not positive integers", () => {
    expect(() => loadConfig({ ...base, MAPGENIE_DAILY_BUDGET: "0" })).toThrow(
      /MAPGENIE_DAILY_BUDGET/,
    );
    expect(() => loadConfig({ ...base, MAPGENIE_POLL_MS: "fast" })).toThrow(/MAPGENIE_POLL_MS/);
    expect(() => loadConfig({ ...base, MAPGENIE_FINAL_DELAY_MS: "-1" })).toThrow(
      /MAPGENIE_FINAL_DELAY_MS/,
    );
  });

  it("applies defaults", () => {
    const c = loadConfig(base);
    expect(c.port).toBe(8080);
    expect(c.staticDir).toBe("dist/web");
    expect(c.outlineApiKey).toBeNull();
    expect(c.outlineScheduleDocId).toBeNull();
  });

  it("reads optional values", () => {
    const c = loadConfig({
      ...base,
      PORT: "9000",
      OUTLINE_API_KEY: "o",
      OUTLINE_SCHEDULE_DOC_ID: "s1",
    });
    expect(c.port).toBe(9000);
    expect(c.outlineApiKey).toBe("o");
    expect(c.outlineScheduleDocId).toBe("s1");
  });

  it("has no default pinned pages unless configured", () => {
    expect(loadConfig(base).defaultPinnedPages).toEqual([]);
    expect(loadConfig({ ...base, DEFAULT_PINNED_PAGES: "" }).defaultPinnedPages).toEqual([]);
  });

  it("reads default pinned pages: trimmed, without empty entries or duplicates", () => {
    expect(loadConfig({ ...base, DEFAULT_PINNED_PAGES: "A, B ,,A" }).defaultPinnedPages).toEqual([
      "A",
      "B",
    ]);
  });

  it("has no editable pages unless configured", () => {
    expect(loadConfig(base).editablePages).toEqual([]);
    expect(loadConfig({ ...base, EDITABLE_PAGES: "" }).editablePages).toEqual([]);
  });

  it("reads editable pages: trimmed, without empty entries or duplicates", () => {
    expect(loadConfig({ ...base, EDITABLE_PAGES: "Notes, Scratch ,,Notes" }).editablePages).toEqual(
      ["Notes", "Scratch"],
    );
  });

  it("names every missing required variable", () => {
    expect(() => loadConfig({})).toThrow(/STEAM_API_KEY.*STEAM_ID.*RA_API_KEY.*RA_USERNAME/s);
  });

  it("rejects a non-numeric port", () => {
    expect(() => loadConfig({ ...base, PORT: "abc" })).toThrow(/PORT/);
  });

  it("strips a trailing slash from the Outline base URL", () => {
    expect(
      loadConfig({ ...base, OUTLINE_BASE_URL: "https://o.example.test/" }).outlineBaseUrl,
    ).toBe("https://o.example.test");
  });

  it("defaults the assistant settings", () => {
    const c = loadConfig(base);
    expect(c.agentUrl).toBeNull();
    expect(c.agentToken).toBeNull();
    expect(c.assistantPerMinute).toBe(10);
    expect(c.assistantPerDay).toBe(150);
  });

  it("reads the assistant settings", () => {
    const c = loadConfig({
      ...base,
      AGENT_URL: "http://agent.example.test:8080",
      AGENT_TOKEN: "t",
      ASSISTANT_PER_MINUTE: "3",
      ASSISTANT_PER_DAY: "20",
    });
    expect(c.agentUrl).toBe("http://agent.example.test:8080");
    expect(c.agentToken).toBe("t");
    expect(c.assistantPerMinute).toBe(3);
    expect(c.assistantPerDay).toBe(20);
  });

  it("strips a trailing slash from AGENT_URL", () => {
    expect(loadConfig({ ...base, AGENT_URL: "http://agent.example.test/" }).agentUrl).toBe(
      "http://agent.example.test",
    );
  });

  it("treats an empty AGENT_URL or AGENT_TOKEN as absent", () => {
    const c = loadConfig({ ...base, AGENT_URL: "", AGENT_TOKEN: "" });
    expect(c.agentUrl).toBeNull();
    expect(c.agentToken).toBeNull();
  });

  it.each(["not a url", "ftp://agent.example.test"])("rejects AGENT_URL=%j", (raw) => {
    expect(() => loadConfig({ ...base, AGENT_URL: raw })).toThrow(/AGENT_URL/);
  });

  it("no longer reads the Anthropic API settings", () => {
    const c = loadConfig({
      ...base,
      ANTHROPIC_API_KEY: "a",
      ASSISTANT_MODEL: "m",
      ASSISTANT_EFFORT: "extreme",
      ASSISTANT_GUIDE_CHARS: "0",
    }) as unknown as Record<string, unknown>;
    for (const key of [
      "anthropicApiKey",
      "assistantModel",
      "assistantEffort",
      "assistantGuideChars",
    ]) {
      expect(c).not.toHaveProperty(key);
    }
  });

  it.each(["0", "-1", "1.5", "abc", " "])("rejects ASSISTANT_PER_DAY=%j", (raw) => {
    expect(() => loadConfig({ ...base, ASSISTANT_PER_DAY: raw })).toThrow(/ASSISTANT_PER_DAY/);
  });

  it("rejects a bad ASSISTANT_PER_MINUTE", () => {
    expect(() => loadConfig({ ...base, ASSISTANT_PER_MINUTE: "0" })).toThrow(
      /ASSISTANT_PER_MINUTE/,
    );
  });
});
