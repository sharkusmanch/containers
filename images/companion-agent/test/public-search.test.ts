import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { childEnv, claudeArgs, labelArgs, labelEnv } from "../src/argv.js";
import { buildMcp } from "../src/mcp-config.js";
import { Translator } from "../src/translate.js";
import { toolCall } from "./helpers.js";

const endpoint = "http://degoog.search.svc.cluster.local:4444/api/search";
const tool = "mcp__public_web__search";
const pooled = { AGENT_INFERENCE_ROUTE: "pool", AGENT_WEB_SEARCH_URL: endpoint };
const question = {
  model: "opus",
  mcpConfigPath: "/config.json",
  skillsDirs: [],
  appendSystemPrompt: "Question instructions",
  prompt: "question",
};

describe("pool public web search", () => {
  it("offers one clean stdio server, replaces only native search for Ask, and emits the normal UI event", () => {
    const setup = buildMcp(
      { ...pooled, COMPANION_MCP_URL: "http://guide.test", COMPANION_MCP_TOKEN: "fixture" },
      { companion: ["read_guide_page"] },
    );
    expect(setup.allowedTools).toEqual(["mcp__companion__read_guide_page", tool]);
    expect(setup.config.mcpServers.public_web).toEqual({
      type: "stdio",
      command: "/usr/bin/env",
      args: [
        "-i",
        "HOME=${HOME}",
        process.execPath,
        expect.stringMatching(/public-search\.js$/),
        endpoint,
      ],
    });
    const args = claudeArgs({ ...question, allowedTools: setup.allowedTools });
    expect(args[args.indexOf("--tools") + 1]).toBe("Bash,WebFetch,Read,Grep,Glob,Skill");
    expect(args[args.indexOf("--allowedTools") + 1]).toBe(
      "Bash,WebFetch,Read,Grep,Glob,Skill,mcp__companion__read_guide_page," + tool,
    );
    expect(args[args.indexOf("--append-system-prompt") + 1]).toContain("Question instructions");
    expect(args[args.indexOf("--append-system-prompt") + 1]).toContain(tool);
    expect(labelArgs("label")).not.toContain("--mcp-config");
    const env = { ...pooled, CLAUDE_JOBS_POOL_TOKEN: "fixture" };
    expect(childEnv(env, "/run", ["AGENT_WEB_SEARCH_URL"])).not.toHaveProperty(
      "AGENT_WEB_SEARCH_URL",
    );
    expect(labelEnv(env, "/run")).not.toHaveProperty("AGENT_WEB_SEARCH_URL");
    const translator = new Translator();
    expect(
      toolCall(0, "t", tool, { query: "game guide" }).flatMap((line) => translator.line(line)),
    ).toEqual([{ type: "search", query: "game guide" }]);
    expect(translator.summary().tools).toEqual({ [tool]: 1 });
  });
  it("enables the replacement only for the pool with its exact internal endpoint", () => {
    for (const env of [{}, { AGENT_WEB_SEARCH_URL: endpoint }, { AGENT_INFERENCE_ROUTE: "pool" }]) {
      const setup = buildMcp(env, {});
      expect(setup.allowedTools).toEqual([]);
      const args = claudeArgs({ ...question, allowedTools: [] });
      expect(args[args.indexOf("--tools") + 1]).toContain("WebSearch");
    }
    for (const url of [
      "https://outside.example/api/search",
      endpoint + "?token=x",
      endpoint + "#fragment",
      endpoint.replace("degoog.", "name:pass@degoog."),
    ]) {
      expect(() => buildMcp({ ...pooled, AGENT_WEB_SEARCH_URL: url }, {})).toThrow(
        /AGENT_WEB_SEARCH_URL/,
      );
    }
  });
});

const homes: string[] = [];
const closers: (() => Promise<void>)[] = [];
function newHome() {
  const home = mkdtempSync(join(tmpdir(), "public-search-test-"));
  homes.push(home);
  return home;
}
afterEach(async () => {
  for (const close of closers.splice(0)) await close();
  for (const home of homes.splice(0)) rmSync(home, { recursive: true, force: true });
});
async function backend(handle: (req: IncomingMessage, res: ServerResponse) => void) {
  const server = createServer(handle);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  closers.push(
    () =>
      new Promise<void>((resolve) => {
        server.close(() => resolve());
        server.closeAllConnections();
      }),
  );
  const addr = server.address();
  if (!addr || typeof addr === "string") throw Error("test listener");
  return `http://127.0.0.1:${addr.port}/api/search`;
}
interface Reply {
  id: number;
  result?: {
    isError?: boolean;
    content?: { text: string }[];
    tools?: { name: string; inputSchema: { additionalProperties?: boolean } }[];
    capabilities?: unknown;
  };
  error?: unknown;
}
async function rpc(
  home: string,
  url: string,
  requests: { method: string; params?: unknown }[],
): Promise<Reply[]> {
  const file = fileURLToPath(new URL("../src/public-search.ts", import.meta.url));
  const child = spawn(process.execPath, [file, url], {
    env: { HOME: home },
    stdio: ["pipe", "pipe", "pipe"],
  });
  let stdout = "",
    stderr = "";
  child.stdout.on("data", (part: Buffer) => {
    stdout += part.toString();
  });
  child.stderr.on("data", (part: Buffer) => {
    stderr += part.toString();
  });
  const finished = new Promise<void>((resolve, reject) => {
    child.on("error", reject);
    child.on("close", (code) =>
      code === 0 ? resolve() : reject(Error(stderr || `helper exit ${code}`)),
    );
  });
  child.stdin.end(
    requests.map((r, i) => JSON.stringify({ jsonrpc: "2.0", id: i + 1, ...r }) + "\n").join(""),
  );
  await finished;
  return stdout
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line) as Reply);
}
const search = (args: Record<string, unknown>) => ({
  method: "tools/call",
  params: { name: "search", arguments: args },
});

describe("per-question search process", () => {
  it("sends only q and returns bounded source fields from HTTP(S) hits", async () => {
    const seen: { url: string | undefined; method: string | undefined; sensitive: string[] }[] = [];
    const url = await backend((req, res) => {
      seen.push({
        url: req.url,
        method: req.method,
        sensitive: Object.keys(req.headers).filter((k) =>
          /authorization|cookie|api-key|referer/i.test(k),
        ),
      });
      res.end(
        JSON.stringify({
          private: "unrelated",
          results: [
            {
              title: "One",
              url: "https://example.org/a",
              snippet: "x".repeat(1200),
              secret: "unused",
            },
            { title: "Duplicate", url: "https://example.org/a" },
            { title: "No", url: "file:///etc/hosts" },
            { title: "No", url: "https://user:pass@example.org" },
            ...Array.from({ length: 9 }, (_, i) => ({
              title: `Source ${i}`,
              url: `http://example.net/${i}`,
              snippet: "short",
            })),
          ],
        }),
      );
    });
    const replies = await rpc(newHome(), url, [
      { method: "initialize", params: { protocolVersion: "2025-11-25" } },
      { method: "tools/list" },
      search({ query: "game & guide" }),
    ]);
    expect(replies[0]?.result?.capabilities).toEqual({ tools: {} });
    expect(
      replies[1]?.result?.tools?.map((x) => [x.name, x.inputSchema.additionalProperties]),
    ).toEqual([["search", false]]);
    expect(seen).toEqual([{ method: "GET", url: "/api/search?q=game+%26+guide", sensitive: [] }]);
    const result = JSON.parse(replies[2]?.result?.content?.[0]?.text ?? "null") as {
      results: { title: string; url: string; snippet: string }[];
    };
    expect(result.results).toHaveLength(5);
    expect(Object.keys(result.results[0]!).sort()).toEqual(["snippet", "title", "url"]);
    expect(result.results[0]?.title).toBe("One");
    expect(result.results[0]?.snippet.length).toBeLessThanOrEqual(450);
    expect(result.results[1]?.url).toBe("http://example.net/0");
  });
  it("rejects extra fields and empty or oversized queries before dispatch, even when a new helper opens the same question", async () => {
    let calls = 0;
    const url = await backend((_req, res) => {
      calls++;
      res.end('{"results":[]}');
    });
    const home = newHome();
    const invalid = await rpc(home, url, [
      search({ query: "title", statusBlock: "private" }),
      search({ query: "a\nb" }),
      search({ query: " " }),
      search({ query: "x".repeat(300) }),
    ]);
    expect(invalid.every((x) => x.result?.isError)).toBe(true);
    expect(calls).toBe(0);
    const callsForOneQuestion = await Promise.all(
      Array.from({ length: 7 }, () => rpc(home, url, [search({ query: "public game" })])),
    );
    expect(calls).toBe(3);
    expect(callsForOneQuestion.flat().filter((x) => x.result?.isError)).toHaveLength(4);
    const fresh = await rpc(newHome(), url, [search({ query: "another public game" })]);
    expect(calls).toBe(4);
    expect(fresh[0]?.result?.content?.[0]?.text).toMatch(/no .*results|"results":\[\]/i);
  });
  it("counts failed HTTP attempts, refuses redirects and ignores oversized or malformed replies", async () => {
    const paths: string[] = [];
    const url = await backend((req, res) => {
      paths.push(req.url ?? "");
      if (paths.length === 1) {
        res.writeHead(302, { location: "/should-not-follow" });
        res.end();
      } else if (paths.length === 2) {
        res.writeHead(200);
        res.write(" ".repeat(300_000));
        res.end();
      } else res.end('{"wrong":true}');
    });
    const replies = await rpc(
      newHome(),
      url,
      Array.from({ length: 4 }, () => search({ query: "one" })),
    );
    expect(paths).toEqual(Array(3).fill("/api/search?q=one"));
    expect(replies).toHaveLength(4);
    expect(replies.every((x) => x.result?.isError)).toBe(true);
    expect(replies[3]?.result?.content?.[0]?.text).toMatch(/limit/i);
  });
});
