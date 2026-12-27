// node cloudflare/watcher/test.mjs
import assert from "node:assert"; import { DatabaseSync } from "node:sqlite"; import { readFileSync } from "node:fs"; import worker, { look } from "./worker.js";
const db = new DatabaseSync(":memory:"); db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
const stmt = (q, a = []) => ({ bind: (...b) => stmt(q, b), first: async () => db.prepare(q).get(...a) ?? null, run: async () => db.prepare(q).run(...a), all: () => ({ results: db.prepare(q).all(...a) }) });
const env = { TARGET: "x", DB: { prepare: (q) => stmt(q), batch: async (l) => l.map((s) => s.all()) } };
let up = true, mails = [], broken = false; const ask = async () => (up ? "" : "HTTP 530"), send = async (_e, s) => { if (broken) throw new Error("no"); mails.push(s); };
const t0 = Math.round(Date.now() / 1000) - 7200; let m = 0; const go = async (n) => { for (let i = 0; i < n; i++) await look(env, t0 + 60 * m++, ask, send); };
const seen = async () => (await worker.fetch(new Request("https://x/"), env)).json();
await go(3); assert.deepEqual(await seen(), { away: null, outages: [] });
up = false; await go(1); up = true; await go(1); assert.equal((await seen()).outages.length, 0, "one failed minute is no outage");
up = false; await go(3); assert.equal((await seen()).away.why, "HTTP 530"); assert.equal(mails.length, 0);
broken = true; await go(3); broken = false; assert.equal(mails.length, 0); await go(4); assert.deepEqual(mails, ["Plane Alerts does not answer"], "told once, also when the first mail failed");
up = true; await go(2); assert.equal(mails[1], "Plane Alerts is back"); const s = await seen(); assert.equal(s.away, null); assert.equal(s.outages.length, 1); assert.equal(s.outages[0].ended - s.outages[0].began, 600);
assert.equal((await worker.fetch(new Request("https://x/", { method: "POST" }), env)).status, 405); console.log("watcher ok");
