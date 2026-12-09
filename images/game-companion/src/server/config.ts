export interface Config {
  port: number;
  staticDir: string;
  steamApiKey: string;
  steamId: string;
  raApiKey: string;
  raUsername: string;
  /** Explicit additional games eligible for anonymous RA lookups; closed by default. */
  additionalRaGameIds: string[];
  outlineBaseUrl: string;
  /** Null until the read-only key is provisioned; the guide index then reports unavailable. */
  outlineApiKey: string | null;
  outlineCollectionId: string;
  outlineGuidesParentId: string;
  outlineScheduleDocId: string | null;
  /** Titles of the guide pages pinned by default, in order; empty when none are configured. */
  defaultPinnedPages: string[];
  /** Titles of pages that are for typing in; the web client never applies reader mode to them. */
  editablePages: string[];
  /** Base URL of the Claude Code agent service; Ask is off unless it and the token are set. */
  agentUrl: string | null;
  /** Bearer token for the agent service. */
  agentToken: string | null;
  assistantPerMinute: number;
  assistantPerDay: number;
  /** Bearer token for the MCP endpoint; null keeps the endpoint off (404). */
  mcpToken: string | null;
  /** Entra app (client) ID for Xbox sign-in; null keeps Xbox off entirely. */
  xboxClientId: string | null;
  /** Directory holding the Xbox refresh-token file (the only persistent state). */
  xboxStateDir: string;
  /** Map Genie account email; null (with the password) unless both are set. Map Genie is then off. */
  mapgenieEmail: string | null;
  /** Map Genie account password, exactly as given. */
  mapgeniePassword: string | null;
  /** The least time between two reads of one Map Genie game; never under 120000 ms. */
  mapgeniePollMs: number;
  /** How long after play stops the one last Map Genie read is made. */
  mapgenieFinalDelayMs: number;
  /** Requests to Map Genie allowed per UTC day. */
  mapgenieDailyBudget: number;
  /** Time between two anonymous checks of Map Genie; 0 turns them off, else never under 600000 ms. */
  mapgenieCanaryMs: number;
}

/** The floor of `MAPGENIE_POLL_MS`; lower values are raised to it. */
const MAPGENIE_POLL_FLOOR_MS = 120_000;
/** The floor of a non-zero `MAPGENIE_CANARY_MS`; lower values are raised to it. */
const MAPGENIE_CANARY_FLOOR_MS = 600_000;

const REQUIRED = [
  "STEAM_API_KEY",
  "STEAM_ID",
  "RA_API_KEY",
  "RA_USERNAME",
  "OUTLINE_BASE_URL",
  "OUTLINE_COLLECTION_ID",
  "OUTLINE_GUIDES_PARENT_ID",
] as const;

export function loadConfig(env: NodeJS.ProcessEnv): Config {
  const missing = REQUIRED.filter((k) => !env[k]);
  if (missing.length > 0) throw new Error(`Missing required environment: ${missing.join(", ")}`);
  const port = Number(env.PORT ?? "8080");
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("PORT must be 1-65535");
  const need = (k: (typeof REQUIRED)[number]): string => env[k] as string;
  // Map Genie signs in with both or not at all. The password is not trimmed: a space may be part of it.
  const mapgenieEmail = env.MAPGENIE_EMAIL?.trim() || null;
  const mapgeniePassword = env.MAPGENIE_PASSWORD || null;
  const mapgenie = mapgenieEmail !== null && mapgeniePassword !== null;
  return {
    port,
    staticDir: env.STATIC_DIR ?? "dist/web",
    steamApiKey: need("STEAM_API_KEY"),
    steamId: need("STEAM_ID"),
    raApiKey: need("RA_API_KEY"),
    raUsername: need("RA_USERNAME"),
    additionalRaGameIds: parseRaIds(env.RA_ADDITIONAL_GAME_IDS),
    outlineBaseUrl: need("OUTLINE_BASE_URL").replace(/\/+$/, ""),
    outlineApiKey: env.OUTLINE_API_KEY || null,
    outlineCollectionId: need("OUTLINE_COLLECTION_ID"),
    outlineGuidesParentId: need("OUTLINE_GUIDES_PARENT_ID"),
    outlineScheduleDocId: env.OUTLINE_SCHEDULE_DOC_ID || null,
    defaultPinnedPages: parseTitles(env.DEFAULT_PINNED_PAGES),
    editablePages: parseTitles(env.EDITABLE_PAGES),
    agentUrl: parseAgentUrl(env.AGENT_URL),
    agentToken: env.AGENT_TOKEN || null,
    assistantPerMinute: positiveInt(env, "ASSISTANT_PER_MINUTE", 10),
    assistantPerDay: positiveInt(env, "ASSISTANT_PER_DAY", 150),
    mcpToken: env.COMPANION_MCP_TOKEN || null,
    xboxClientId: env.XBOX_CLIENT_ID?.trim() || null,
    xboxStateDir: env.XBOX_STATE_DIR || "/data",
    mapgenieEmail: mapgenie ? mapgenieEmail : null,
    mapgeniePassword: mapgenie ? mapgeniePassword : null,
    mapgeniePollMs: Math.max(positiveInt(env, "MAPGENIE_POLL_MS", 300_000), MAPGENIE_POLL_FLOOR_MS),
    mapgenieFinalDelayMs: positiveInt(env, "MAPGENIE_FINAL_DELAY_MS", 180_000),
    mapgenieDailyBudget: positiveInt(env, "MAPGENIE_DAILY_BUDGET", 400),
    mapgenieCanaryMs: canaryMs(nonNegativeInt(env, "MAPGENIE_CANARY_MS", 21_600_000)),
  };
}

function parseAgentUrl(raw: string | undefined): string | null {
  if (raw === undefined || raw === "") return null;
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new Error("AGENT_URL must be an http(s) URL");
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("AGENT_URL must be an http(s) URL");
  }
  return raw.replace(/\/+$/, "");
}

function canaryMs(ms: number): number {
  return ms === 0 ? 0 : Math.max(ms, MAPGENIE_CANARY_FLOOR_MS);
}

function nonNegativeInt(env: NodeJS.ProcessEnv, name: string, fallback: number): number {
  const raw = env[name];
  if (raw === undefined || raw === "") return fallback;
  const n = Number(raw);
  if (raw.trim() === "" || !Number.isSafeInteger(n) || n < 0) {
    throw new Error(`${name} must be a whole number of milliseconds (0 turns it off)`);
  }
  return n;
}

function positiveInt(env: NodeJS.ProcessEnv, name: string, fallback: number): number {
  const raw = env[name];
  if (raw === undefined || raw === "") return fallback;
  const n = Number(raw);
  if (raw.trim() === "" || !Number.isSafeInteger(n) || n < 1) {
    throw new Error(`${name} must be a positive integer`);
  }
  return n;
}

/** Comma-separated titles: trimmed, empty entries dropped, duplicates dropped keeping the first. */
function parseTitles(raw: string | undefined): string[] {
  const titles = (raw ?? "").split(",").map((t) => t.trim());
  return [...new Set(titles.filter((t) => t !== ""))];
}

function parseRaIds(raw: string | undefined): string[] {
  if (raw === undefined || raw.trim() === "") return [];
  const ids = raw.split(",").map((id) => id.trim());
  if (ids.some((id) => !/^[1-9]\d*$/.test(id) || !Number.isSafeInteger(Number(id)))) {
    throw new Error("RA_ADDITIONAL_GAME_IDS must be comma-separated positive integer game IDs");
  }
  return [...new Set(ids)];
}
