// Looks at the server once a minute from outside. When the server has no power or no internet it cannot tell anybody itself.
// Bindings: DB (D1), TARGET, OWNER, FROM (text), MAIL_KEY (the mail key, encrypted for UNLOCK), UNLOCK (secret, a private key).
const MAIL_AFTER_S = 300, COUNTS_FROM = 2;

async function answers(url) {
  try {
    const r = await fetch(url, { signal: AbortSignal.timeout(12000), cache: "no-store", headers: { "user-agent": "plane-alerts-watcher" } });
    if (r.status >= 500) return `HTTP ${r.status}`; // 530 and 502: the tunnel or the program behind it is gone
    await r.arrayBuffer();
    return "";
  } catch (e) { return e.name === "TimeoutError" ? "no answer" : "not reachable"; }
}

async function mail(env, subject, text) {
  if (!env.MAIL_KEY || !env.UNLOCK) return;
  const bytes = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0)), rsa = { name: "RSA-OAEP", hash: "SHA-256" };
  const lock = await crypto.subtle.importKey("pkcs8", bytes(env.UNLOCK), rsa, false, ["decrypt"]);
  const key = new TextDecoder().decode(await crypto.subtle.decrypt(rsa, lock, bytes(env.MAIL_KEY))).trim();
  const r = await fetch("https://api.resend.com/emails", { method: "POST", headers: { authorization: `Bearer ${key}`, "content-type": "application/json", "user-agent": "plane-alerts-watcher" }, body: JSON.stringify({ from: env.FROM, to: [env.OWNER], subject, text }) });
  if (!r.ok) throw new Error(`mail refused: ${r.status}`);
}

export async function look(env, now = Math.round(Date.now() / 1000), ask = answers, send = mail) {
  let why = await ask(env.TARGET);
  if (why) why = await ask(env.TARGET); // one lost packet is no outage
  const was = (await env.DB.prepare("SELECT * FROM state WHERE id = 1").first()) ?? { fails: 0, since: 0, why: "", mailed: 0 };
  const keep = (s) => env.DB.prepare("INSERT OR REPLACE INTO state (id, fails, since, why, mailed) VALUES (1, ?, ?, ?, ?)").bind(s.fails, s.since, s.why, s.mailed).run();
  if (!why) {
    if (!was.fails) return;
    if (was.fails >= COUNTS_FROM) await env.DB.prepare("INSERT INTO outages (began, ended, why) VALUES (?, ?, ?)").bind(was.since, now, was.why).run();
    await keep({ fails: 0, since: 0, why: "", mailed: 0 });
    if (was.mailed) await send(env, "Plane Alerts is back", `The server answers again. It was away for ${Math.round((now - was.since) / 60)} minutes.\n\nThe Uptime page of the admin area says why, as far as the server could find out.`);
    return;
  }
  const next = { fails: was.fails + 1, since: was.fails ? was.since : now, why, mailed: was.mailed };
  if (!next.mailed && next.fails >= COUNTS_FROM && now - next.since >= MAIL_AFTER_S) {
    try { await send(env, "Plane Alerts does not answer", `No answer since ${new Date(next.since * 1000).toISOString().slice(0, 16).replace("T", " ")} UTC (${why}).\n\nCheck the power and the internet at home first. You get one more email when it is back.`); next.mailed = 1; } catch { /* tried again in a minute */ }
  }
  await keep(next);
}

export default {
  scheduled: (_event, env, ctx) => ctx.waitUntil(look(env)),
  async fetch(request, env) {
    if (request.method !== "GET") return new Response(null, { status: 405 });
    const since = Math.round(Date.now() / 1000) - 90 * 86400;
    const [state, outages] = await env.DB.batch([env.DB.prepare("SELECT fails, since, why FROM state WHERE id = 1"), env.DB.prepare("SELECT began, ended, why FROM outages WHERE ended > ? ORDER BY began DESC LIMIT 500").bind(since)]);
    const s = state.results[0], away = s && s.fails >= COUNTS_FROM ? { began: s.since, why: s.why } : null;
    return Response.json({ away, outages: outages.results }, { headers: { "cache-control": "public, max-age=30", "x-content-type-options": "nosniff" } });
  },
};
