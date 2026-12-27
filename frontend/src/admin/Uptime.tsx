import { useMemo, useState } from "react";
import { useResource } from "@/app/useResource";
import { int, stamp } from "@/lib/format";
import { Empty, Note, Segmented, Skeleton } from "@/ui/kit";
import { Group, PageHead } from "@/ui/Shell";

type Num = number | null;
interface Outage { id: string; began: number; ended: number; seconds: number; cause: string; cause_text: string; is_bug: boolean; detail: { last_minute?: Record<string, Num> | null; internet_before?: boolean } }
type Point = { at: number } & Record<string, Num>;
interface Report { days: number; known_since: string; uptime_pct: number; own_fault_s: number; down_s: number; restarts: number; running_s: number; internet: boolean; step_s: number; outages: Outage[]; outside: { began: number; seconds: number; why: string }[] | null; highs: Record<string, Num>; series: Point[]; parts: { name: string; state: string; restarts: number; last_error: string; vital: boolean }[] }
const DAYS = [["1", "24 hours"], ["7", "7 days"], ["30", "30 days"], ["90", "90 days"]] as const;
type Days = (typeof DAYS)[number][0];
const long = (s: number) => (s < 60 ? `${Math.round(s)} s` : s < 3600 ? `${Math.round(s / 60)} min` : s < 172800 ? `${(s / 3600).toFixed(s < 36000 ? 1 : 0)} h` : `${Math.floor(s / 86400)} days`);
const at = (t: number) => stamp(new Date(t * 1000).toISOString());
const MB = (v: Num) => (v === null ? "–" : v >= 1000 ? `${(v / 1024).toFixed(1)} GB` : `${Math.round(v)} MB`), MS = (v: Num) => (v === null ? "–" : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`), S = (v: Num) => (v === null ? "–" : `${Math.round(v)} s`);
const CHARTS: [string, string, (v: Num) => string][] = [["rss_mb", "Memory", MB], ["cpu_pct", "Processor, 100% is one core", (v) => (v === null ? "–" : `${Math.round(v)}%`)], ["round_ms", "Alert round", MS], ["answer_ms", "Time to answer", MS], ["requests", "Requests a minute", (v) => int(v)], ["data_age_s", "Age of the flight data", S], ["swap_mb", "Swapped out", MB]];

/** One measure over time: the highest value of each step, so that a short peak is not averaged away. */
function Line({ k, name, say, r, from, to }: { k: string; name: string; say: (v: Num) => string; r: Report; from: number; to: number }) {
  const [on, setOn] = useState<number | null>(null), pts = useMemo(() => r.series.filter((p) => p[k] !== null && p[k] !== undefined), [r, k]);
  if (!pts.length) return <figure className="up-c"><figcaption><b>{name}</b><span>Nothing recorded yet</span></figcaption></figure>;
  const top = Math.max(1, ...pts.map((p) => p[k]!)), x = (t: number) => ((t - from) / (to - from)) * 100, y = (v: number) => 58 - (v / top) * 52;
  // A gap in the recording stays a gap.
  const d = pts.map((p, i) => `${!i || p.at - pts[i - 1].at > r.step_s * 2.5 ? "M" : "L"}${x(p.at).toFixed(2)} ${y(p[k]!).toFixed(2)}${pts.length === 1 ? "h.6" : ""}`).join("");
  const near = (clientX: number, box: DOMRect) => { const t = from + ((clientX - box.left) / box.width) * (to - from); setOn(pts.reduce((b, p, i) => (Math.abs(p.at - t) < Math.abs(pts[b].at - t) ? i : b), 0)); }, p = on === null ? null : pts[on];
  return (
    <figure className="up-c"><figcaption><b>{name}</b><span className="num">{p ? `${say(p[k])}, ${at(p.at)}` : `Highest ${say(r.highs[`${k}_most`])}, usually ${say(r.highs[`${k}_usual`])}`}</span></figcaption>
      <div tabIndex={0} role="img" aria-label={`${name}. Highest ${say(r.highs[`${k}_most`])}, usually ${say(r.highs[`${k}_usual`])}. Arrow keys read single values.`} onPointerMove={(e) => near(e.clientX, e.currentTarget.getBoundingClientRect())} onPointerLeave={() => setOn(null)} onBlur={() => setOn(null)} onKeyDown={(e) => { const s = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0; if (s) { e.preventDefault(); setOn((o) => Math.max(0, Math.min(pts.length - 1, (o ?? pts.length) + s))); } }}>
        <svg viewBox="0 0 100 60" preserveAspectRatio="none" aria-hidden><path className="g" d="M0 58H100M0 6H100" /><path className="l" d={d} /></svg>{p ? <><i style={{ left: `${x(p.at)}%` }} /><em style={{ left: `${x(p.at)}%`, top: `${(y(p[k]!) / 60) * 100}%` }} /></> : null}</div></figure>
  );
}
export function Uptime() {
  const [days, setDays] = useState<Days>("7"), res = useResource<Report>(`/api/v7/admin/uptime?days=${days}`, 60_000), r = res.data;
  const to = Date.now() / 1000, from = to - Number(days) * 86400, known = r ? Math.max(from, Date.parse(r.known_since) / 1000) : from, stopped = r?.parts.filter((p) => p.state !== "running") ?? [];
  return (
    <>
      <PageHead title={!r ? "Uptime" : r.uptime_pct >= 100 ? "Up the whole time." : `Up ${r.uptime_pct.toFixed(r.uptime_pct > 99.9 ? 2 : 1)}% of the time.`} actions={<Segmented label="Time" value={days} onChange={setDays} options={DAYS.map(([id, label]) => ({ id, label }))} />}>
        {r ? <>{r.own_fault_s ? <>Plane Alerts itself caused {long(r.own_fault_s)} of {long(r.down_s)} away.</> : r.down_s ? <>Away for {long(r.down_s)}, never because of Plane Alerts itself.</> : <>No outage recorded.</>}{known > from + 3600 ? <> Recorded since {at(known)}.</> : null}</> : null}</PageHead>
      {res.error ? <Note tone="warn">{res.error}</Note> : null}
      {r && !r.internet ? <Note tone="warn">The server cannot reach the internet right now.</Note> : null}
      {stopped.length ? <Note tone="bad"><b>{stopped.map((p) => p.name).join(", ")}</b> {stopped.some((p) => p.state === "stopped") ? "stopped and could not be started again. Restart the server." : "stopped and is about to start again."}</Note> : null}
      {!r ? res.loading ? <Skeleton rows={4} height={90} /> : null : <>
        <div className="up-line" role="img" aria-label={`${r.outages.length} outages in this time`}><i className="up-none" style={{ width: `${((known - from) / (to - from)) * 100}%` }} />{r.outages.map((o) => <i key={o.id} className={o.is_bug ? "bug" : ""} title={`${o.cause_text}, ${long(o.seconds)}, ${at(o.began)}`} style={{ left: `${(Math.max(0, o.began - from) / (to - from)) * 100}%`, width: `max(3px, ${((o.ended - Math.max(from, o.began)) / (to - from)) * 100}%)` }} />)}</div>
        <div className="up-ends"><span>{at(from)}</span><span>Now</span></div>
        <div className="figs"><div><b className="num">{long(r.running_s)}</b><span>since the last start</span></div><div><b className="num">{r.restarts}</b><span>restarts</span></div><div><b className="num">{r.outages.filter((o) => o.is_bug).length}</b><span>crashes</span></div><div><b className="num">{MB(r.highs.rss_mb_most)}</b><span>most memory</span></div><div><b className="num">{r.highs.free_gb_least === null ? "–" : `${Math.round(r.highs.free_gb_least)} GB`}</b><span>least free disk</span></div></div>
        <Group title="Outages" text="Kept for ever. Only a crash of Plane Alerts counts as a bug and goes to the Prediction Lab.">{r.outages.length ? <ul className="rows">{r.outages.map((o) => <li key={o.id}><div className="rw"><b>{o.cause_text}</b><span>{at(o.began)}{o.is_bug && o.detail.last_minute ? `. Just before: ${MB(o.detail.last_minute.rss_mb ?? null)} memory, alert round ${MS(o.detail.last_minute.round_ms ?? null)}` : ""}</span></div><span className="num">{long(o.seconds)}</span><span className={`tag ${o.is_bug ? "bad" : ""}`}>{o.is_bug ? "Bug" : "Not a bug"}</span></li>)}</ul> : <Empty title="None in this time">Short restarts show up here as well.</Empty>}</Group>
        {r.outside ? <Group title="Seen from outside" text="A small program at Cloudflare looks at the server once a minute. It also sees when the home has no internet or power.">{r.outside.length ? <ul className="rows">{r.outside.map((o) => <li key={o.began}><div className="rw"><b>Nobody could reach the server</b><span>{at(o.began)}</span></div><span className="num">{long(o.seconds)}</span></li>)}</ul> : <p className="hint">It always got an answer.</p>}</Group> : null}
        <Group title="Load" text={`The highest value of every ${long(r.step_s)}. Point at a line, or use the arrow keys, to read one.`}><div className="up-cs">{CHARTS.map(([k, name, say]) => <Line key={k} k={k} name={name} say={say} r={r} from={from} to={to} />)}</div></Group>
        <Group title="Parts" text="A part that stops is started again by itself, up to five times in half an hour."><ul className="rows">{r.parts.map((p) => <li key={p.name}><div className="rw"><b>{p.name.replace(/^v7-/, "").replace(/-/g, " ")}</b>{p.restarts ? <span>Started again {p.restarts} times. Last reason: {p.last_error}</span> : null}</div><span className={`tag ${p.state === "running" ? "go" : p.state === "stopped" ? "bad" : ""}`}>{{ running: "Running", waiting: "Starting again", stopped: "Stopped" }[p.state] ?? p.state}</span></li>)}</ul></Group>
      </>}
    </>
  );
}
