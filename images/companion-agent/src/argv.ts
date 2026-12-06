import { MCP_SECRET_ENV, PUBLIC_WEB_SEARCH_TOOL } from "./mcp-config.js";

/**
 * The built-in tools the agent gets, and no others: never Agent/Task (sub-agents get their own
 * tool policy), Write, Edit or NotebookEdit. `Skill` is what shows the model the skill list
 * (the plugins loaded with --plugin-dir, plus Claude Code's built-in skills); without it
 * the model sees no skills at all.
 */
export const BUILTIN_TOOLS = [
  "Bash",
  "WebSearch",
  "WebFetch",
  "Read",
  "Grep",
  "Glob",
  "Skill",
] as const;

export interface ClaudeRun {
  model: string;
  mcpConfigPath: string;
  /** Allowlisted `mcp__<server>__<tool>` names. */
  allowedTools: string[];
  /** Plugin directories, each loaded with its own --plugin-dir. */
  skillsDirs: string[];
  /** The request's instructions when the project folder has no CLAUDE.md, else null. */
  appendSystemPrompt: string | null;
  prompt: string;
}

/** The `claude` arguments for one question. The prompt comes last, after `--`. */
export function claudeArgs(run: ClaudeRun): string[] {
  const localSearch = run.allowedTools.includes(PUBLIC_WEB_SEARCH_TOOL);
  const tools = localSearch ? BUILTIN_TOOLS.filter((tool) => tool !== "WebSearch") : BUILTIN_TOOLS;
  const instructions = localSearch
    ? [
        run.appendSystemPrompt,
        `Use ${PUBLIC_WEB_SEARCH_TOOL} wherever the guide says WebSearch. Send only brief public search terms, such as game or item names. Keep player identifiers, saved progress, guide text and conversation history private. Use the returned sources as evidence.`,
      ]
        .filter(Boolean)
        .join("\n\n")
    : run.appendSystemPrompt;
  return [
    "-p",
    "--output-format",
    "stream-json",
    "--verbose",
    "--include-partial-messages",
    "--model",
    run.model,
    "--mcp-config",
    run.mcpConfigPath,
    "--strict-mcp-config",
    "--tools",
    tools.join(","),
    "--allowedTools",
    [...tools, ...run.allowedTools].join(","),
    "--permission-mode",
    "dontAsk",
    "--no-session-persistence",
    "--setting-sources",
    "user,project",
    ...run.skillsDirs.flatMap((dir) => ["--plugin-dir", dir]),
    ...(instructions === null ? [] : ["--append-system-prompt", instructions]),
    // The option lists above are variadic: `--` keeps the prompt from being read as one of them,
    // or as an option when it starts with a dash.
    "--",
    run.prompt,
  ];
}

/** The model that writes rail labels: small and fast, the task needs no more. */
export const LABEL_MODEL = "haiku";

/**
 * The `claude` arguments for one label run: haiku, a single JSON result, and nothing to act
 * with. `--tools ""` offers no built-in tool, `--strict-mcp-config` with no `--mcp-config` loads
 * no MCP server, no `--plugin-dir` is given and `--disable-slash-commands` turns skills off.
 */
export function labelArgs(prompt: string): string[] {
  return [
    "-p",
    "--output-format",
    "json",
    "--model",
    LABEL_MODEL,
    "--strict-mcp-config",
    "--tools",
    "",
    "--disable-slash-commands",
    "--permission-mode",
    "dontAsk",
    "--no-session-persistence",
    "--",
    prompt,
  ];
}

const SHARED_ENV = ["PATH", "LANG", "TZ"] as const;
const POOL_CA = "/etc/claude-unlimited-ca/ca.crt";

/** The only provider credentials passed into either kind of Claude process. */
export function inferenceEnv(base: Record<string, string | undefined>): Record<string, string> {
  const route = base.AGENT_INFERENCE_ROUTE ?? "direct";
  if (route === "direct") {
    const token = base.CLAUDE_CODE_OAUTH_TOKEN;
    return token === undefined ? {} : { CLAUDE_CODE_OAUTH_TOKEN: token };
  }
  if (route !== "pool") throw new Error("AGENT_INFERENCE_ROUTE must be direct or pool");
  const token = base.CLAUDE_JOBS_POOL_TOKEN;
  if (!token || !/^[A-Za-z0-9._~+/-]+=*$/.test(token) || token.trim() !== token) {
    throw new Error("CLAUDE_JOBS_POOL_TOKEN must contain a valid gateway bearer");
  }
  return {
    ANTHROPIC_BASE_URL: "https://claude-unlimited.toolbox.svc.cluster.local:8443",
    ANTHROPIC_AUTH_TOKEN: token,
    NODE_EXTRA_CA_CERTS: POOL_CA,
  };
}

// Set by the service itself. CLAUDE_PLUGIN_ROOT is here only to keep it off AGENT_CHILD_ENV:
// Claude Code substitutes it per plugin inside each skill's text, and the service must not set a
// single value for several plugins.
const SET = [
  "HOME",
  "CLAUDE_PLUGIN_ROOT",
  "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
  "DISABLE_AUTOUPDATER",
  "ENABLE_TOOL_SEARCH",
] as const;

/** Names AGENT_CHILD_ENV may not list: the service controls them. */
const CONTROLLED_ENV = new Set<string>([
  ...SHARED_ENV,
  "CLAUDE_CODE_OAUTH_TOKEN",
  "REDLIB_URL",
  "AGENT_WEB_SEARCH_URL",
  ...SET,
]);

/** Secrets the claude child must never get, whatever AGENT_CHILD_ENV says. */
const SECRET_ENV = new Set(["AGENT_TOKEN", "CLAUDE_JOBS_POOL_TOKEN", ...MCP_SECRET_ENV]);

/** An Ask skill's extra environment cannot replace the pool, its trust or its credentials. */
export function reservedChildEnv(name: string, route: string | undefined): boolean {
  return (
    CONTROLLED_ENV.has(name) ||
    SECRET_ENV.has(name) ||
    (route === "pool" &&
      /^(?:ANTHROPIC_|CLAUDE_|OPENAI_|CODEX_|AZURE_OPENAI_|NODE_|SSL_CERT_|(?:ALL|HTTP|HTTPS|NO)_PROXY$)/.test(
        name,
      ))
  );
}

/**
 * The environment of one label run: PATH, LANG, TZ, the selected provider, the run's HOME,
 * and the service's own switches that keep claude from updating itself or calling home. No skill
 * settings (REDLIB_URL) and no AGENT_CHILD_ENV names: a label run has no tools to use them.
 */
export function labelEnv(
  base: Record<string, string | undefined>,
  runHome: string,
): Record<string, string> {
  const env = inferenceEnv(base);
  for (const key of SHARED_ENV) {
    const value = base[key];
    if (value !== undefined) env[key] = value;
  }
  env.HOME = runHome;
  env.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = "1";
  env.DISABLE_AUTOUPDATER = "1";
  return env;
}

/** The environment of one claude run, built as an allowlist. */
export function childEnv(
  base: Record<string, string | undefined>,
  runHome: string,
  extraNames: readonly string[],
): Record<string, string> {
  const env = labelEnv(base, runHome);
  const extra = extraNames.filter((name) => !reservedChildEnv(name, base.AGENT_INFERENCE_ROUTE));
  for (const key of ["REDLIB_URL", ...extra]) {
    const value = base[key];
    if (value !== undefined) env[key] = value;
  }
  // MCP tools stay loaded up front: deferred behind ToolSearch (not in --tools) they would be
  // unreachable.
  env.ENABLE_TOOL_SEARCH = "false";
  // CLAUDE_PLUGIN_ROOT is never copied or set (it is in CONTROLLED_ENV, so no extra name copies
  // it): Claude Code expands it per plugin in skill text.
  return env;
}
