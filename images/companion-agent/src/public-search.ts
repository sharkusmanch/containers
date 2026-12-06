import { writeFileSync } from "node:fs";
import { isAbsolute, join } from "node:path";
import { createInterface } from "node:readline";

// One instance per Claude MCP connection. Reconnects and parallel processes share the same
// question HOME, so reserve a slot on disk before every outbound attempt, including failures.
const SEARCH_LIMIT = 3;
const MAX_RESPONSE_BYTES = 256 * 1024;
const MAX_QUERY = 256;

function reserveSearch(home: string): boolean {
  for (let slot = 1; slot <= SEARCH_LIMIT; slot++) {
    try {
      writeFileSync(join(home, `.public-web-search-${slot}`), "", { flag: "wx", mode: 0o600 });
      return true;
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
    }
  }
  return false;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value);

function shortText(value: unknown, max: number): string {
  return typeof value === "string" ? value.replace(/\s+/gu, " ").trim().slice(0, max) : "";
}

interface Source {
  title: string;
  url: string;
  snippet: string;
}

function publicSources(payload: unknown): Source[] {
  if (!isRecord(payload) || !Array.isArray(payload.results)) throw Error("Invalid search response");
  const sources: Source[] = [];
  const seen = new Set<string>();
  for (const hit of payload.results) {
    if (!isRecord(hit) || typeof hit.url !== "string" || hit.url.length > 2048) continue;
    const title = shortText(hit.title, 180);
    const url = URL.parse(hit.url);
    if (
      !title ||
      !url ||
      !["http:", "https:"].includes(url.protocol) ||
      url.username ||
      url.password ||
      seen.has(url.href)
    )
      continue;
    seen.add(url.href);
    sources.push({ title, url: url.href, snippet: shortText(hit.snippet, 450) });
    if (sources.length === 5) break;
  }
  return sources;
}

function toolResult(text: string, isError = false) {
  return { content: [{ type: "text", text }], isError };
}

async function search(endpoint: string, home: string, args: unknown) {
  if (
    !isRecord(args) ||
    Object.keys(args).length !== 1 ||
    typeof args.query !== "string" ||
    args.query.length > MAX_QUERY ||
    !args.query.trim() ||
    /\p{Cc}/u.test(args.query)
  ) {
    return toolResult("Supply one brief, single-line public search query.", true);
  }
  try {
    if (!reserveSearch(home))
      return toolResult("Public search limit reached for this question (three searches).", true);
    const url = new URL(endpoint);
    url.searchParams.set("q", args.query.trim());
    const response = await fetch(url, {
      method: "GET",
      headers: { accept: "application/json" },
      credentials: "omit",
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
    });
    if (
      !response.ok ||
      !response.body ||
      Number(response.headers.get("content-length")) > MAX_RESPONSE_BYTES
    ) {
      await response.body?.cancel();
      throw Error("Unavailable");
    }
    const chunks: Uint8Array[] = [];
    let bytes = 0;
    for await (const chunk of response.body as AsyncIterable<Uint8Array>) {
      bytes += chunk.byteLength;
      if (bytes > MAX_RESPONSE_BYTES) throw Error("Oversized result");
      chunks.push(chunk);
    }
    const payload: unknown = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    return toolResult(JSON.stringify({ results: publicSources(payload) }));
  } catch {
    return toolResult("Public web search unavailable. No sources were retrieved.", true);
  }
}

const searchTool = {
  name: "search",
  description:
    "Search the public web for a game or item using public terms only. Three requests per question. Results contain source titles, URLs and snippets; an empty list supplies no evidence.",
  inputSchema: {
    type: "object",
    properties: { query: { type: "string", minLength: 1, maxLength: MAX_QUERY } },
    required: ["query"],
    additionalProperties: false,
  },
  annotations: { readOnlyHint: true },
};

async function serve(endpoint: string, home: string) {
  const send = (response: unknown) => process.stdout.write(JSON.stringify(response) + "\n");
  for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
    let req: unknown;
    try {
      req = JSON.parse(line);
    } catch {
      send({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } });
      continue;
    }
    if (!isRecord(req) || req.jsonrpc !== "2.0" || typeof req.method !== "string") {
      send({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "Invalid request" } });
      continue;
    }
    if (req.id === undefined) continue; // Notifications, including notifications/initialized.
    const reply = { jsonrpc: "2.0", id: req.id };
    switch (req.method) {
      case "initialize":
        send({
          ...reply,
          result: {
            protocolVersion: "2025-11-25",
            capabilities: { tools: {} },
            serverInfo: { name: "public-web", version: "1.0.0" },
          },
        });
        break;
      case "ping":
        send({ ...reply, result: {} });
        break;
      case "tools/list":
        send({ ...reply, result: { tools: [searchTool] } });
        break;
      case "tools/call":
        if (!isRecord(req.params) || req.params.name !== "search")
          send({ ...reply, error: { code: -32602, message: "Unknown tool" } });
        else send({ ...reply, result: await search(endpoint, home, req.params.arguments) });
        break;
      default:
        send({ ...reply, error: { code: -32601, message: "Method not found" } });
    }
  }
}

// The service supplies a fixed, validated URL in the MCP startup command; tool calls only supply q.
const endpoint = process.argv[2],
  home = process.env.HOME;
if (!endpoint || !home || !isAbsolute(home)) process.exit(1);
await serve(endpoint, home);
