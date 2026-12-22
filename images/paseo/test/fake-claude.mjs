#!/usr/bin/env node
// Stand-in for Claude Code. argv[1]'s name says which account it is; FAKE_SCRIPT says how it behaves.
import fs from "node:fs"; import path from "node:path"; import readline from "node:readline"; import crypto from "node:crypto";
const role = path.basename(process.argv[1]).startsWith("pool") ? "pool" : "sub";
const args = process.argv.slice(2);
if (args.includes("--version")) { console.log("2.1.355 (Claude Code)"); process.exit(0); }
const dir = process.env.FAKE_DIR; const script = JSON.parse(fs.readFileSync(path.join(dir, "script.json"), "utf8"))[role];
const log = (o) => fs.appendFileSync(path.join(dir, "log.jsonl"), JSON.stringify({ role, pid: process.pid, ...o }) + "\n");
const flag = (n) => { const eq = args.find((a) => a.startsWith(n + "=")); if (eq) return eq.slice(n.length + 1); const i = args.indexOf(n); return i < 0 ? null : args[i + 1]; };
const SID = script.sessionId ?? flag("--resume") ?? flag("--session-id") ?? "11111111-1111-4111-8111-111111111111";
log({ ev: "spawn", resume: flag("--resume"), args });
const send = (o) => process.stdout.write(JSON.stringify({ uuid: crypto.randomUUID(), session_id: SID, ...o }) + "\n");
const usage = { input_tokens: 10, output_tokens: 5, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 };
const assistant = (text, extra = {}) => send({ type: "assistant", parent_tool_use_id: null, message: { id: "msg_" + crypto.randomUUID(), type: "message", role: "assistant", model: "claude-opus-5-6", content: [{ type: "text", text }], stop_reason: "end_turn", stop_sequence: null, usage }, ...extra });
const result = (o) => send({ type: "result", subtype: "success", duration_ms: 5, duration_api_ms: 5, is_error: false, num_turns: 1, result: "", stop_reason: "end_turn", total_cost_usd: 0.01, usage, modelUsage: {}, permission_denials: [], ...o });
let turn = 0;
const rl = readline.createInterface({ input: process.stdin });
rl.on("line", async (line) => {
  const m = JSON.parse(line);
  if (m.type === "control_request") {
    if (m.request.subtype === "interrupt") log({ ev: "interrupt" });
    process.stdout.write(JSON.stringify({ type: "control_response", response: { subtype: "success", request_id: m.request_id, response: m.request.subtype === "initialize" ? { commands: [], models: [], agents: [], output_style: "default", available_output_styles: [], account: {} } : {} } }) + "\n");
    return;
  }
  if (m.type !== "user") return;
  log({ ev: "user", content: m.message.content });
  const step = script.turns[Math.min(turn++, script.turns.length - 1)];
  if (step === "die") process.exit(3);
  if (step === "hang") return;
  if (m.uuid) send({ type: "command_lifecycle", command_uuid: m.uuid, state: "started" });
  send({ type: "system", subtype: "init", cwd: process.cwd(), claude_code_version: "2.1.355", model: "claude-opus-5-6", tools: [], mcp_servers: [], permissionMode: "default", slash_commands: [], apiKeySource: "none", output_style: "default", skills: [], plugins: [] });
  fs.mkdirSync(path.dirname(process.env.FAKE_TRANSCRIPT), { recursive: true });
  if (!script.noTranscript) fs.appendFileSync(process.env.FAKE_TRANSCRIPT, JSON.stringify({ type: "user", sessionId: SID, uuid: m.uuid ?? crypto.randomUUID(), message: m.message, timestamp: new Date().toISOString() }) + "\n");
  if (step === "limit") {
    send({ type: "rate_limit_event", rate_limit_info: { status: "rejected", rateLimitType: "five_hour", resetsAt: 1 } });
    assistant("You've hit your session limit", { error: "rate_limit" });
    result({ is_error: true, api_error_status: 429, result: "You've hit your session limit" });
  } else if (step === "credits") {
    send({ type: "rate_limit_event", rate_limit_info: { status: "rejected", errorCode: "credits_required" } });
    assistant("Add credits to continue", { error: "rate_limit" });
    result({ is_error: true, api_error_status: 429, result: "Add credits to continue" });
  } else if (step === "overloaded") {
    assistant("Overloaded", { error: "server_error" });
    result({ is_error: true, api_error_status: 529, result: "API Error: 529 Overloaded" });
  } else if (step === "burst429") {
    assistant("Rate limited", { error: "rate_limit" });
    result({ is_error: true, api_error_status: 429, result: "API Error: 429 too many requests" });
  } else { assistant(step.say); result({ result: step.say }); }
});
rl.on("close", () => process.exit(0));
