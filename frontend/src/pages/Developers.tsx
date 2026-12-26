import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Check, Copy, Play } from "lucide-react";
import { API, API_SHOWN, copyToClipboard } from "@/lib/api";
import { feet } from "@/lib/format";
import { Brand, Button, Input, PlaneGlyph, Segmented } from "@/ui/kit";
import { HourChart } from "@/ui/HourChart";
import { Sources } from "@/ui/Sources";

interface Param { k: string; label: string; def: string; hint?: string; path?: boolean }
interface Endpoint { id: string; path: string; title: string; text: string; params: Param[] }
const LAT: Param = { k: "lat", label: "Latitude", def: "0", hint: "-90 to 90" }, LON: Param = { k: "lon", label: "Longitude", def: "0", hint: "-180 to 180" };
const ENDPOINTS: Endpoint[] = [
  { id: "overhead", path: "/api/v1/overhead", title: "Overhead now", text: "Aircraft around a point, nearest first, for any place on earth. Places are worked out from the last report, and position_age_s says how old that is.", params: [LAT, LON, { k: "radius_km", label: "Radius, km", def: "50", hint: "1 to 150" }] },
  { id: "next60", path: "/api/v1/next60", title: "The next hour", text: "Aircraft expected to pass a point within 60 minutes, each with a time, a closest distance and a confidence.", params: [LAT, LON, { k: "radius_km", label: "Radius, km", def: "20", hint: "2 to 100" }] },
  { id: "visibility", path: "/api/v1/visibility", title: "Can you see it?", text: "Sun height and darkness at a point, with a plain verdict for spotting.", params: [LAT, LON] },
  { id: "aircraft", path: "/api/v1/aircraft/{icao_hex}", title: "One airframe", text: "Registration, type, operator and build year for a 24-bit ICAO address.", params: [{ k: "icao_hex", label: "ICAO hex", def: "4BA92F", hint: "Six hex characters", path: true }] },
  { id: "routes", path: "/api/v1/routes/{callsign}", title: "Where it is going", text: "The route a callsign is known to fly, when the route history has it.", params: [{ k: "callsign", label: "Callsign", def: "THY1", path: true }] },
  { id: "stats", path: "/api/v1/stats", title: "Totals", text: "Passes, aircraft and rare sightings recorded across public stations.", params: [] },
  { id: "limits", path: "/api/v1/limits", title: "Your quota", text: "What your address, or your key, has left this minute and today.", params: [] },
  { id: "health", path: "/api/v1/health", title: "Health", text: "Version and rate policy. Useful as a first call.", params: [] },
];
interface Reply { status: number; ms: number; body: unknown; left: string | null; day: string | null; url: string }
type Lang = "curl" | "js" | "python";

function Json({ value }: { value: unknown }) {
  const text = useMemo(() => JSON.stringify(value, null, 2) ?? "", [value]);
  const parts = useMemo(() => text.slice(0, 60_000).split(/("(?:\\.|[^"\\])*"(?:\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g), [text]);
  return <pre className="json" tabIndex={0} aria-label="Response body"><code>{parts.map((p, i) => i % 2 ? <span key={i} className={p.endsWith(":") ? "jk" : p[0] === '"' ? "js" : "jn"}>{p}</span> : p)}</code></pre>;
}

function Picture({ id, body, params }: { id: string; body: unknown; params: Record<string, string> }) {
  const b = body as Record<string, never> & { rows?: { callsign: string; aircraft_type: string; closest_km: number; confidence: string; predicted_cpa_at: string }[]; aircraft?: { icao_hex: string; callsign: string; aircraft_type: string; category: string; distance_km: number; altitude_ft: number | null }[]; radius_km?: number };
  if (id === "next60" && b.rows) return <HourChart radius={Number(b.radius_km) || 20} items={b.rows.map((r, i) => ({ key: `${r.callsign}-${i}`, callsign: r.callsign, type: r.aircraft_type, at: Date.parse(r.predicted_cpa_at), closest: r.closest_km, confidence: r.confidence }))} />;
  if (id === "overhead" && b.aircraft) {
    const R = Number(b.radius_km) || 50;
    return <figure className="slice"><div className="slice-in">{b.aircraft.map((a) => <span key={a.icao_hex} className="slice-p" style={{ left: `${(a.distance_km / R) * 100}%`, bottom: `${Math.min(1, (a.altitude_ft ?? 0) / 45000) * 100}%` }} title={`${a.callsign} ${a.aircraft_type}, ${a.distance_km} km, ${feet(a.altitude_ft)}`}><PlaneGlyph type={a.aircraft_type} category={a.category} size={26} heading={90} /></span>)}{!b.aircraft.length ? <p>Nothing is flying in this area right now, as far as receivers can see.</p> : null}</div><figcaption><span>You</span><span>Distance to {R} km, height to 45,000 ft</span></figcaption></figure>;
  }
  if (id === "visibility") {
    const e = Number(b.solar_elevation_deg), a = ((90 - Math.max(-30, Math.min(80, e))) * Math.PI) / 180;
    return <figure className="sun"><svg viewBox="0 0 400 210" aria-hidden><path d="M50 170A150 150 0 0 1 350 170" fill="none" stroke="currentColor" strokeOpacity=".4" strokeDasharray="4 6" /><path d="M0 170H400" stroke="currentColor" strokeWidth="2" /><circle cx={200 - Math.sin(a) * 150} cy={170 - Math.cos(a) * 150} r="13" fill={e > -0.8 ? "currentColor" : "none"} stroke="currentColor" strokeWidth="2" /></svg><figcaption><b>{e.toFixed(1)}°</b> sun height. {String(b.badge_text || (b.conditions_poor ? "Poor conditions" : "Good conditions for spotting"))}</figcaption></figure>;
  }
  return null;
}

export function Developers() {
  const nav = useNavigate();
  const [ep, setEp] = useState(ENDPOINTS[0]), [vals, setVals] = useState<Record<string, string>>(() => Object.fromEntries(ENDPOINTS.flatMap((e) => e.params.map((p) => [p.k, p.def]))));
  const [busy, setBusy] = useState(false), [reply, setReply] = useState<(Reply & { id: string; vals: Record<string, string> }) | null>(null), [err, setErr] = useState(""), [lang, setLang] = useState<Lang>("curl"), [copied, setCopied] = useState(false);
  const seq = useRef(0);
  const path = useMemo(() => {
    let u = ep.path; const q = new URLSearchParams();
    for (const p of ep.params) p.path ? (u = u.replace(`{${p.k}}`, encodeURIComponent(vals[p.k].trim() || p.def))) : q.set(p.k === "radius_km" ? "radius_km" : p.k, vals[p.k]);
    return q.size ? `${u}?${q}` : u;
  }, [ep, vals]);
  const send = async (url = path, e = ep, v = vals) => {
    const id = ++seq.current; setBusy(true); setErr("");
    const t = performance.now();
    try {
      const r = await fetch(API + url, { headers: { Accept: "application/json" } });
      const body = await r.json().catch(() => null);
      if (id === seq.current) setReply({ id: e.id, vals: { ...v }, status: r.status, ms: performance.now() - t, body, left: r.headers.get("x-ratelimit-remaining-minute"), day: r.headers.get("x-ratelimit-remaining-day"), url });
    } catch { if (id === seq.current) { setErr("The request did not reach the server."); setReply(null); } } finally { if (id === seq.current) setBusy(false); }
  };
  useEffect(() => { document.title = "API · Plane Alerts"; void send(); /* first call on open */ // eslint-disable-next-line
  }, []);
  const pick = (e: Endpoint) => { setEp(e); setReply(null); setErr(""); };
  const full = `${API_SHOWN}${path}`;
  const code = lang === "curl" ? `curl "${full}"` : lang === "js" ? `const res = await fetch("${full}");\nconst data = await res.json();` : `import requests\n\ndata = requests.get("${full}", timeout=10).json()`;
  const quota = reply?.left ? Number(reply.left) : null;
  const pic = reply && reply.status === 200 && reply.id === ep.id ? <Picture id={ep.id} body={reply.body} params={reply.vals} /> : null;
  return (
    <div className="dev tarmac">
      <a className="skip" href="#console">Skip to the console</a>
      <header className="dev-head"><Link to="/" className="brand"><Brand /></Link><Button variant="bare" onClick={() => nav("/#api")}>Back to the site</Button></header>
      <main>
        <div className="dev-intro"><h1>Ask the sky a question.</h1><p>Eight endpoints, plain JSON, no key needed. Everything on this page is a live call you can copy.</p></div>
        <div className="dev-grid" id="console">
          <nav aria-label="Endpoints" className="dev-eps">{ENDPOINTS.map((e) => <button key={e.id} type="button" aria-current={ep.id === e.id ? "true" : undefined} onClick={() => pick(e)}><b>{e.title}</b><code>{e.path.replace("/api/v1", "")}</code></button>)}</nav>
          <section className="dev-main" aria-label={ep.title}>
            <h2>{ep.title}</h2><p>{ep.text}</p>
            <form onSubmit={(e) => { e.preventDefault(); void send(); }}>
              {ep.params.length ? <div className="dev-params">{ep.params.map((p) => <Input key={p.k} label={p.label} hint={p.hint} value={vals[p.k]} onChange={(v) => setVals((o) => ({ ...o, [p.k]: v }))} inputMode={p.path ? undefined : "decimal"} />)}</div> : null}
              <div className="dev-url"><span>GET</span><code>{path}</code><Button type="submit" variant="sign" aria-busy={busy}><Play aria-hidden />{busy ? "Sending" : "Send"}</Button></div>
            </form>
            <div className="dev-stat" aria-live="polite">{reply ? <><span className={`tag ${reply.status < 400 ? "go" : "bad"}`}>{reply.status}</span><span className="num">{Math.round(reply.ms)} ms</span>{quota !== null ? <span className="quota" title="Requests left this minute"><i style={{ width: `${(quota / 120) * 100}%` }} /><em className="num">{quota} of 120 left this minute</em></span> : null}{reply.day ? <span className="num">{Number(reply.day).toLocaleString("en-GB")} left today</span> : null}</> : err ? <span className="tag bad">{err}</span> : busy ? <span>{ep.id === "next60" ? "Working through live traffic and route history. This one takes a few seconds." : "Waiting for an answer"}</span> : <span>Press Send to run it.</span>}</div>
            {pic}
            {reply ? <Json value={reply.body} /> : null}
            <div className="dev-code"><div className="dev-code-h"><Segmented label="Language" value={lang} onChange={setLang} options={[{ id: "curl", label: "curl" }, { id: "js", label: "JavaScript" }, { id: "python", label: "Python" }]} /><Button size="sm" onClick={async () => { setCopied(await copyToClipboard(code)); setTimeout(() => setCopied(false), 1600); }}>{copied ? <Check aria-hidden /> : <Copy aria-hidden />}{copied ? "Copied" : "Copy"}</Button></div><pre tabIndex={0}><code>{code}</code></pre></div>
          </section>
        </div>
        <section className="dev-rules"><h2>House rules</h2><dl><div><dt>Limits</dt><dd>120 requests a minute and 5,000 a day for each address. Ask <code>/api/v1/limits</code> what you have left.</dd></div><div><dt>Keys</dt><dd>Only for more than that. Create one under <Link to="/app?tab=email">Advanced settings</Link>, send it as <code>Authorization: Bearer pa_live_…</code> and ask there for a higher limit. Never put a key in an address or on a public page.</dd></div><div><dt>Not now</dt><dd>Over the limit you get a 429, and a 503 when the server is busy. Both carry <code>Retry-After</code> in seconds. Wait that long and carry on.</dd></div><div><dt>Units</dt><dd>Kilometres, feet, knots and UTC timestamps, named in the field.</dd></div><div><dt>Care</dt><dd>Predictions are estimates for spotting. Do not use them to fly, steer or stay safe.</dd></div></dl></section>
        <Sources />
      </main>
    </div>
  );
}
