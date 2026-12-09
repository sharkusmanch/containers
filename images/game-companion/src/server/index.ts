import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { join } from "node:path";
import { AchievementService } from "./achievements.js";
import { AgentClient } from "./agent-client.js";
import { buildDeps } from "./app.js";
import { loadConfig } from "./config.js";
import { Detector } from "./detector.js";
import { GuideIndex } from "./guide-index.js";
import { GuidePageService, type GuidePageServiceOptions } from "./guide-pages.js";
import { LabelService } from "./labels.js";
import { LastPlayedStore } from "./last-played.js";
import { MapGenieAccount, Redactor, redactingLog } from "./mapgenie-account.js";
import { MapGenieCanary } from "./mapgenie-canary.js";
import { MapGenieHttp, userAgentFor } from "./mapgenie-http.js";
import { renderMapGenieMetrics } from "./mapgenie-metrics.js";
import { MapGenieProgress } from "./mapgenie-progress.js";
import { MapGenieReader } from "./mapgenie-reader.js";
import { mapgenieView } from "./mapgenie-view.js";
import { OutlineClient } from "./outline.js";
import { PlatformMemory } from "./platform-memory.js";
import { AskLimiter } from "./rate-limit.js";
import { RaClient } from "./ra.js";
import { createHandler } from "./routes.js";
import { SteamClient } from "./steam.js";
import { XboxAuth } from "./xbox-auth.js";
import { XboxClient } from "./xbox.js";

const config = loadConfig(process.env);
/** Rail label renames admitted per rolling minute, all callers together. */
const RENAMES_PER_MINUTE = 30;
const log = (msg: string, extra: Record<string, unknown> = {}): void =>
  console.log(JSON.stringify({ msg, ...extra }));

const steam = new SteamClient({ apiKey: config.steamApiKey, steamId: config.steamId });
const ra = new RaClient({ apiKey: config.raApiKey, username: config.raUsername });
const outline = config.outlineApiKey
  ? new OutlineClient({ baseUrl: config.outlineBaseUrl, apiKey: config.outlineApiKey })
  : null;
if (!outline) log("outline key missing; guide index disabled");

// Xbox exists only with a client ID: no sign-in, polling or memory file without one.
async function startXbox(clientId: string) {
  const auth = new XboxAuth({
    clientId,
    stateDir: config.xboxStateDir,
    log: (line) => log(line),
  });
  await auth.load();
  const memory = new PlatformMemory({ file: join(config.xboxStateDir, "platforms.json") });
  // A broken memory file only loses which platform each guide was last seen on.
  await memory.load().catch(() => log("platform memory unreadable; starting empty"));
  return { auth, client: new XboxClient({ auth }), memory };
}
const xbox = config.xboxClientId ? await startXbox(config.xboxClientId) : null;
log(xbox ? "xbox enabled" : "xbox disabled (no client id)");

// The last Steam and Xbox games, kept in the state directory so a restart does not hand "last
// played" to RetroAchievements. Read before the detector first answers.
const lastPlayed = new LastPlayedStore({
  file: join(config.xboxStateDir, "last-played.json"),
  log,
});
await lastPlayed.load();

// Fixed messages only: an upstream error can carry a URL with an API key in it.
const detector = new Detector({
  steam,
  ra,
  lastPlayed,
  ...(xbox
    ? {
        xbox: xbox.client,
        xboxConnected: () => xbox.auth.status().state === "connected",
      }
    : {}),
  onStatus: (source, ok) => log(`${source} polling ${ok ? "recovered" : "failed"}`),
});
const index = new GuideIndex({
  source: outline,
  collectionId: config.outlineCollectionId,
  guidesParentId: config.outlineGuidesParentId,
  scheduleDocId: config.outlineScheduleDocId,
  memory: xbox?.memory ?? null,
});
const achievements = new AchievementService({
  steam,
  ra,
  ...(xbox ? { xbox: xbox.client } : {}),
});
// Each load of a guide's pages re-reads its Map Genie needs table, once Map Genie is set up.
let onGuideLoad: GuidePageServiceOptions["onLoad"];
const pages = new GuidePageService({
  index,
  source: outline,
  onLoad: (hubId, loaded, complete) => onGuideLoad?.(hubId, loaded, complete),
});

const ask =
  config.agentUrl && config.agentToken
    ? {
        origin: new URL(config.outlineBaseUrl).origin,
        limiter: new AskLimiter({
          perMinute: config.assistantPerMinute,
          perDay: config.assistantPerDay,
        }),
        agent: new AgentClient({ url: config.agentUrl, token: config.agentToken, log }),
      }
    : null;
log(ask ? "assistant enabled" : "assistant disabled (no agent)");

// Rail labels: the common mapping and the names typed on the page always; Haiku-generated ones,
// cached in the same file in the state directory, only with an agent.
const labels = new LabelService({
  file: join(config.xboxStateDir, "labels.json"),
  agent: ask?.agent ?? null,
  log,
});
await labels.load();

// package.json sits two levels above dist/server in the image and in a local build.
const { version } = JSON.parse(
  readFileSync(new URL("../../package.json", import.meta.url), "utf8"),
) as { version: string };

// Map Genie exists only with both credentials: no request, sign-in or state directory without
// them. It reads the account's finds while a game whose guide links a Map Genie map is played.
async function startMapGenie(email: string, password: string) {
  const redactor = new Redactor();
  redactor.remember(email, password);
  // Every Map Genie log line goes through the redactor, and so does every string value with it.
  const mgLog = redactingLog(redactor, log);
  const stateDir = join(config.xboxStateDir, "mapgenie");
  const http = new MapGenieHttp({
    stateDir,
    dailyBudget: config.mapgenieDailyBudget,
    userAgent: userAgentFor(version),
    log: mgLog,
  });
  await http.load();
  const account = new MapGenieAccount({ http, email, password, stateDir, redactor, log: mgLog });
  await account.load();
  const reader = new MapGenieReader({
    http,
    account,
    cacheDir: join(stateDir, "cache"),
    log: mgLog,
  });
  const progress = new MapGenieProgress({
    detector,
    index,
    pages,
    reader,
    http,
    account,
    stateDir,
    pollMs: config.mapgeniePollMs,
    finalDelayMs: config.mapgenieFinalDelayMs,
    log: mgLog,
  });
  await progress.load();
  // An anonymous look at the sign-in form on a timer, played or not, for the metrics.
  const canary = new MapGenieCanary({ http, intervalMs: config.mapgenieCanaryMs, log: mgLog });
  return { http, progress, canary };
}
const mapgenie =
  config.mapgenieEmail !== null && config.mapgeniePassword !== null
    ? await startMapGenie(config.mapgenieEmail, config.mapgeniePassword)
    : null;
log(mapgenie ? "mapgenie enabled" : "mapgenie disabled (no credentials)");
if (mapgenie) {
  onGuideLoad = (hubId, loaded, complete) => mapgenie.progress.guideLoaded(hubId, loaded, complete);
}

const mcp = config.mcpToken ? { token: config.mcpToken, version } : null;
log(mcp ? "mcp endpoint enabled" : "mcp endpoint disabled (no token)");

detector.start();
mapgenie?.progress.start();
mapgenie?.canary.start();
// While Outline stays unreachable the index retries every few seconds; log only the first
// failure of a run, not every retry.
let lastRefreshFailed = false;
index.startAutoRefresh({
  onResult: (ok) => {
    if (ok || !lastRefreshFailed) log("guide index refresh", { ok, hubs: index.hubs().length });
    lastRefreshFailed = !ok;
  },
});

const handler = createHandler(
  buildDeps({
    staticDir: config.staticDir,
    defaultPins: config.defaultPinnedPages,
    editablePages: config.editablePages,
    additionalRaGameIds: config.additionalRaGameIds,
    detector,
    index,
    achievements,
    pages,
    ask,
    mcp,
    memory: xbox?.memory ?? null,
    labels,
    // Renaming a page's rail button takes the Ask route's origin check: only the page itself may.
    rename: {
      origin: new URL(config.outlineBaseUrl).origin,
      limiter: new AskLimiter({ perMinute: RENAMES_PER_MINUTE, perDay: Number.POSITIVE_INFINITY }),
    },
    // Starting a sign-in takes the Ask route's origin check: only the page itself may.
    xbox: xbox
      ? { origin: new URL(config.outlineBaseUrl).origin, auth: xbox.auth, client: xbox.client }
      : null,
    mapgenieMetrics: () =>
      renderMapGenieMetrics(
        mapgenie ? { ...mapgenie.progress.snapshot(), canary: mapgenie.canary.snapshot() } : null,
      ),
    // The values in memory only: answering this never makes a Map Genie request.
    mapgenie: (hubId) =>
      index.tree(hubId)
        ? mapgenieView(mapgenie?.progress.snapshot() ?? null, index.mapGenieSlugs(hubId))
        : null,
    log,
  }),
);
const server = createServer((req, res) => void handler(req, res));
server.listen(config.port, "0.0.0.0", () => log("listening", { port: config.port }));

for (const signal of ["SIGTERM", "SIGINT"] as const) {
  process.on(signal, () => {
    detector.stop();
    mapgenie?.progress.stop();
    mapgenie?.canary.stop();
    index.stopAutoRefresh();
    // Label work under way (a request, a cache write), the last-played file's held-back write and
    // the Map Genie request count's queued writes get up to 3 s to finish.
    const labelsDone = Promise.race([
      Promise.all([labels.close(), lastPlayed.close(), mapgenie?.http.settled()]),
      new Promise<void>((resolve) => setTimeout(resolve, 3000).unref()),
    ]);
    const serverClosed = new Promise<void>((resolve) => server.close(() => resolve()));
    server.closeIdleConnections();
    void Promise.all([serverClosed, labelsDone]).then(() => process.exit(0));
    setTimeout(() => process.exit(0), 5000).unref();
  });
}
