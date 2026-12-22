// Behaviour of claude-quota-fallback.patch: a Claude turn that hits the subscription limit is
// resumed once through PASEO_CLAUDE_QUOTA_FALLBACK_COMMAND, and nothing else switches.
// Runs Paseo's real session code and the real Claude SDK against two fake `claude` programs.
//   CLAUDE_DIR=<paseo install>/@getpaseo/server/dist/server/server/agent/providers/claude \
//     node --test quota.test.mjs
// CLAUDE_DIR defaults to this image's install. Seven of the eleven cases fail without the patch.
import test from "node:test"; import assert from "node:assert/strict"; import fs from "node:fs"; import path from "node:path"; import os from "node:os";
const base = process.env.CLAUDE_DIR ?? "/usr/local/lib/node_modules/@getpaseo/cli/node_modules/@getpaseo/server/dist/server/server/agent/providers/claude"; const { ClaudeAgentClient } = await import(path.join(base, "agent.js"));
const quiet = { info() {}, warn() {}, error() {}, debug() {}, trace() {}, child() { return quiet; } };
const SID = "11111111-1111-4111-8111-111111111111";
const until = async (fn, what, ms = 9000) => { const end = Date.now() + ms; while (Date.now() < end) { const v = fn(); if (v) return v; await new Promise((r) => setTimeout(r, 15)); } throw new Error("timed out waiting for " + what); };
async function setup(t, script, { fallback = true, env = {} } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "qt-")); const cwd = path.join(dir, "work"); fs.mkdirSync(cwd);
  for (const n of ["sub-claude", "pool-claude"]) { fs.copyFileSync(new URL("./fake-claude.mjs", import.meta.url), path.join(dir, n)); fs.chmodSync(path.join(dir, n), 0o755); }
  fs.writeFileSync(path.join(dir, "script.json"), JSON.stringify(script));
  const pool = path.join(dir, "pool-claude"); const cfg = path.join(dir, "cfg");
  const client = new ClaudeAgentClient({ logger: quiet, resolveBinary: async () => path.join(dir, "sub-claude"), resolveVersion: async () => "2.1.355",
    runtimeSettings: { env: { FAKE_DIR: dir, CLAUDE_CONFIG_DIR: cfg, FAKE_TRANSCRIPT: path.join(cfg, "projects", "p", SID + ".jsonl"), ...(fallback ? { PASEO_CLAUDE_QUOTA_FALLBACK_COMMAND: pool } : {}), ...env } } });
  const session = await client.createSession({ provider: "claude", cwd, model: "claude-opus-5-6", providerOptions: {} }, { agentId: "a1" }, {});
  const events = []; session.subscribe((e) => events.push(e));
  t.after(async () => { await session.close(); fs.rmSync(dir, { recursive: true, force: true }); });
  const log = () => { try { return fs.readFileSync(path.join(dir, "log.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l)); } catch { return []; } };
  const ends = () => events.filter((e) => ["turn_completed", "turn_failed", "turn_canceled"].includes(e.type));
  const run = async (text) => { const n = ends().length; await session.startTurn(text); await until(() => ends().length > n, "turn end"); return ends().at(-1); };
  const said = () => events.filter((e) => e.type === "timeline" && e.item.type === "assistant_message").map((e) => e.item.text);
  const alive = (pid) => { try { process.kill(pid, 0); return !/\) Z /.test(fs.readFileSync(`/proc/${pid}/stat`, "utf8")); } catch { return false; } };
  return { session, events, log, ends, run, said, alive, spawns: () => log().filter((l) => l.ev === "spawn") };
}
const opt = { concurrency: true };
test("quota", opt, async (t) => { await Promise.all([
  t.test("limit resumes the same turn through the pool", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"] }, pool: { turns: [{ say: "done by pool" }] } });
    assert.equal((await s.run("do the work")).type, "turn_completed");
    assert.deepEqual(s.ends().map((e) => e.type), ["turn_completed"]);
    assert.equal(s.events.filter((e) => e.type === "turn_started").length, 1);
    assert.deepEqual(s.said(), ["done by pool"]);
    assert.deepEqual(s.spawns().map((l) => [l.role, l.resume]), [["sub", null], ["pool", SID]]);
    assert.match(s.spawns()[1].args[0], /^--/);
    assert.deepEqual(s.log().filter((l) => l.ev === "user" && l.role === "pool").map((l) => l.content), [""]);
    assert.equal(s.alive(s.spawns()[0].pid), false);
  }),
  t.test("later turns stay on the pool", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"] }, pool: { turns: [{ say: "one" }, { say: "two" }] } });
    await s.run("first"); assert.equal((await s.run("second")).type, "turn_completed");
    assert.deepEqual(s.said(), ["one", "two"]); assert.equal(s.spawns().length, 2);
  }),
  t.test("credits_required also resumes", async (t) => {
    const s = await setup(t, { sub: { turns: ["credits"] }, pool: { turns: [{ say: "ok" }] } });
    assert.equal((await s.run("x")).type, "turn_completed"); assert.deepEqual(s.said(), ["ok"]);
  }),
  t.test("a limit on the pool too fails once, without looping", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"] }, pool: { turns: ["limit"] } });
    const end = await s.run("x"); assert.equal(end.type, "turn_failed"); assert.match(end.error, /session limit/);
    assert.equal(s.spawns().length, 2);
  }),
  t.test("without the setting the turn fails as upstream does", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"] }, pool: { turns: [{ say: "no" }] } }, { fallback: false });
    const end = await s.run("x"); assert.equal(end.type, "turn_failed"); assert.match(end.error, /session limit/); assert.equal(s.spawns().length, 1);
  }),
  t.test("a relative command is ignored", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"] }, pool: { turns: [{ say: "no" }] } }, { env: { PASEO_CLAUDE_QUOTA_FALLBACK_COMMAND: "claude-pooled" } });
    const end = await s.run("x"); assert.equal(end.type, "turn_failed"); assert.match(end.error, /session limit/); assert.equal(s.spawns().length, 1);
  }),
  t.test("overload and burst 429 errors do not switch", async (t) => {
    const s = await setup(t, { sub: { turns: ["overloaded", "burst429", { say: "fine" }] }, pool: { turns: [{ say: "no" }] } });
    assert.equal((await s.run("x")).type, "turn_failed"); assert.equal((await s.run("y")).type, "turn_failed"); assert.equal((await s.run("z")).type, "turn_completed");
    assert.deepEqual(s.spawns().map((l) => l.role).filter((r) => r === "pool"), []);
  }),
  t.test("no saved transcript means no switch", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"], noTranscript: true }, pool: { turns: [{ say: "no" }] } });
    assert.equal((await s.run("x")).type, "turn_failed"); assert.equal(s.spawns().length, 1);
  }),
  t.test("a pool that opens another session is rejected and retired", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"] }, pool: { sessionId: "22222222-2222-4222-8222-222222222222", turns: [{ say: "wrong chat" }] } });
    const end = await s.run("x"); assert.equal(end.type, "turn_failed"); assert.match(end.error, /did not resume the original session/);
    assert.deepEqual(s.said(), []); assert.equal(s.session.id, SID); await until(() => !s.alive(s.spawns()[1].pid), "pool exit");
  }),
  t.test("a pool that dies fails the turn, and the next turn tries the subscription", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"] }, pool: { turns: ["die"] } });
    assert.equal((await s.run("x")).type, "turn_failed");
    const n = s.spawns().length; await s.session.startTurn("again"); await until(() => s.spawns().length > n, "respawn");
    assert.equal(s.spawns()[n].role, "sub"); await until(() => s.ends().length >= 2, "second end");
  }),
  t.test("cancel while the pool is resuming retires it", async (t) => {
    const s = await setup(t, { sub: { turns: ["limit"] }, pool: { turns: ["hang"] } });
    await s.session.startTurn("x"); await until(() => s.log().some((l) => l.role === "pool" && l.ev === "user"), "pool prompt");
    await s.session.interrupt(); await until(() => s.ends().length, "cancel");
    assert.deepEqual(s.ends().map((e) => e.type), ["turn_canceled"]); await until(() => !s.alive(s.spawns()[1].pid), "pool exit");
  }),
]); });
