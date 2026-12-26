import { useRef, useState } from "react";
import { Upload } from "lucide-react";
import { apiDelete, apiPatch, apiPost } from "@/lib/api";
import { ago, errText, feet, int, km } from "@/lib/format";
import { typeName } from "@/lib/silhouette";
import { Button, Field, Note, PlaneGlyph, Select, Skeleton, Switch, useNotify } from "@/ui/kit";
import { Confirm, Group } from "@/ui/Shell";
import { useResource } from "./useResource";

interface Service { id: string; name: string; kind: "flights" | "summary"; two_parts: boolean; counts: string; least_s: number; usual_s: number; a_day: number; cost: number; help: string }
interface Key { service: string; shown: string; every_s: number; a_day: number; enabled: boolean; used: number; last_ok_at: string | null; last_error: string }
const MOST = 64 * 1024, PACES = [30, 60, 90, 120, 180, 300, 600, 900, 1800, 3600, 7200];
const pace = (s: number) => (s < 60 ? `${s} seconds` : s < 120 ? (s === 60 ? "minute" : `${s} seconds`) : s < 3600 ? `${s / 60} minutes` : s === 3600 ? "hour" : `${s / 3600} hours`);
/** What a day at this pace uses up, and when the allowance would be gone. */
function Use({ s, every, day }: { s: Service; every: number; day: number }) {
  const need = Math.ceil(86400 / every) * s.cost;
  return need <= day ? <>About {int(need)} of {int(day)} {s.counts} a day.</> : <>That needs {int(need)} {s.counts} a day. After {int(day)}, about {Math.max(1, Math.floor((day / need) * 24))} hours, it stops until midnight UTC.</>;
}
export function OwnKeys() {
  const res = useResource<{ keys: Key[]; services: Service[] }>("/api/v7/me/own-keys", 60_000), notify = useNotify(), [id, setId] = useState("opensky"), [text, setText] = useState(""), [file, setFile] = useState(""), [every, setEvery] = useState(0), [busy, setBusy] = useState(""), [err, setErr] = useState(""), pick = useRef<HTMLInputElement>(null);
  const d = res.data, s = d?.services.find((x) => x.id === id), chosen = every || s?.usual_s || 0;
  const run = async (k: string, fn: () => Promise<string>) => { setBusy(k); setErr(""); try { notify("success", await fn()); await res.reload(); } catch (e) { setErr(errText(e, "That did not work.")); } finally { setBusy(""); } };
  const read = async (f?: File) => { if (!f) return; setErr(""); if (f.size > MOST) { setErr("This file is too big. A key file is only a few lines long."); return; } setText(await f.text()); setFile(f.name); };
  const paces = (x: Service, now = 0) => [...new Set([...PACES.filter((p) => p >= x.least_s), ...(now ? [now] : [])])].sort((a, b) => a - b).map((p) => [String(p), `Every ${pace(p)}`] as [string, string]);
  return (
    <Group title="Your own keys" text="Used only for you, stored encrypted, and never shown again. Alerts work without them.">
      {!d || !s ? res.error ? <Note tone="bad">{res.error}</Note> : <Skeleton rows={2} /> : <>
        {d.keys.length ? <ul className="ok-list">{d.keys.map((k) => { const x = d.services.find((y) => y.id === k.service); return x ? <li key={k.service}>
          <Switch checked={k.enabled} disabled={busy === k.service} onChange={(v) => void run(k.service, async () => { await apiPatch(`/api/v7/me/own-keys/${k.service}`, { enabled: v }); return v ? "Switched on" : "Switched off"; })} label={x.name} hint={k.last_error || (k.last_ok_at ? `Key ${k.shown}, last used ${ago(k.last_ok_at)}` : `Key ${k.shown}, not used yet`)} />
          <div className="ok-more">{x.kind === "flights" ? <><Select label="Ask" value={String(k.every_s)} onChange={(v) => void run(k.service, async () => { await apiPatch(`/api/v7/me/own-keys/${k.service}`, { every_s: Number(v) }); return "Saved"; })} options={paces(x, k.every_s)} /><p>{int(k.used)} used today. <Use s={x} every={k.every_s} day={k.a_day} /></p></> : <p>Writes your daily summary.</p>}<Confirm ask="Really delete?" busy={busy === `x${k.service}`} onYes={() => void run(`x${k.service}`, async () => { await apiDelete(`/api/v7/me/own-keys/${k.service}`); return "Key deleted"; })}>Delete</Confirm></div></li> : null; })}</ul> : null}
        <form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void run("new", async () => { await apiPost("/api/v7/me/own-keys", { service: id, text, ...(s.kind === "flights" ? { every_s: chosen } : {}) }); setText(""); setFile(""); return `${s.name} accepted the key`; }); }}>
          <div className="cols"><Select label="Service" value={id} onChange={(v) => { setId(v); setEvery(0); setErr(""); }} options={d.services.map((x) => [x.id, `${x.name}, ${x.kind === "flights" ? "flights" : "summary"}`])} />{s.kind === "flights" ? <Select label="Ask" value={String(chosen)} onChange={(v) => setEvery(Number(v))} options={paces(s)} /> : null}</div>
          <Field label={s.two_parts ? "Client ID and secret" : "Key"} hint={s.kind === "flights" ? <>{s.help} <Use s={s} every={chosen} day={s.a_day} /></> : s.help}>{(fid, h) => <div className="with-btn"><input id={fid} aria-describedby={h} className="in" type="password" autoComplete="off" maxLength={MOST} value={file ? "" : text} placeholder={file ? `From ${file}` : s.two_parts ? "ID:secret, or upload the file" : ""} onChange={(e) => { setText(e.target.value); setFile(""); }} /><Button onClick={() => pick.current?.click()}><Upload aria-hidden />Upload a file</Button></div>}</Field>
          <input ref={pick} type="file" hidden accept=".json,.txt,.env,.csv,application/json,text/plain,text/csv" onChange={(e) => { void read(e.target.files?.[0]); e.target.value = ""; }} />
          {err ? <Note tone="bad">{err}</Note> : null}
          <div><Button type="submit" variant="ink" busy={busy === "new"} disabled={!text.trim()}>Check and save</Button></div>
        </form></>}
    </Group>
  );
}
/** The aircraft that the person's own keys see right now. Nobody else gets them. */
export function OwnSky() {
  const { data: d } = useResource<{ sources: { name: string; age_s: number }[]; count: number; aircraft: { icao_hex: string; callsign: string; aircraft_type: string; distance_km: number; altitude_ft: number | null; heading_deg: number | null; age_s: number }[] }>("/api/v7/me/own-sky", 30_000), [all, setAll] = useState(false);
  if (!d?.sources.length) return null;
  return (
    <><div className="list-h"><h2>Around you, from your keys</h2><span>{d.sources.map((x) => `${x.name}, ${x.age_s < 60 ? `${x.age_s} s` : `${Math.round(x.age_s / 60)} min`} ago`).join(" · ")}</span></div>
      {d.aircraft.length ? <ul className="flights own">{d.aircraft.slice(0, all ? 40 : 5).map((a) => <li key={a.icao_hex}><div className="fl-row"><PlaneGlyph type={a.aircraft_type} size={32} heading={a.heading_deg ?? 0} /><span className="fl-id"><b className="mono">{a.callsign || a.icao_hex}</b><span>{typeName(a.aircraft_type) || a.aircraft_type || "Type not known"}</span></span><span className="fl-n"><b className="num">{km(a.distance_km)}</b><span>away</span></span><span className="fl-n"><b className="num">{feet(a.altitude_ft)}</b><span>height</span></span></div></li>)}</ul> : <p>Nothing within 80 km.</p>}
      {d.aircraft.length > 5 ? <div><Button size="sm" onClick={() => setAll(!all)}>{all ? "Show fewer" : `Show all ${d.aircraft.length}`}</Button></div> : null}</>
  );
}
