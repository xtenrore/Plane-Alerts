import { useMemo, useState } from "react";
import { RefreshCw } from "lucide-react";
import { ago, clock, eta, feet, km, plural } from "@/lib/format";
import { typeName } from "@/lib/silhouette";
import { Button, Empty, Note, PlaneGlyph, Segmented, Skeleton } from "@/ui/kit";
import { HourChart } from "@/ui/HourChart";
import { PageHead } from "@/ui/Shell";
import type { HourRes, HourRow, PassRow, PlaneSeed } from "./types";
import { OwnSky } from "./OwnKeys";
import { useLive } from "./useLive";
import { useResource, useTick } from "./useResource";

const atOf = (r: HourRow) => { const t = Date.parse(r.predicted_cpa_at); return Number.isNaN(t) ? Date.now() + r.eta_seconds * 1000 : t; };
export const seedOf = (r: HourRow): PlaneSeed => ({ icao_hex: r.icao_hex, callsign: r.callsign, aircraft_type: r.aircraft_type, registration: r.registration, operator: r.operator, category: r.category, cpa_km: r.closest_km, altitude_ft: r.altitude_ft, ground_speed_kt: r.ground_speed_kt, at: atOf(r), confidence: r.confidence, source_detail: r.source_detail, links: r.links, next60: true });
const seedOfPass = (p: PassRow): PlaneSeed => ({ pass_id: p.id, icao_hex: p.icao_hex, callsign: p.callsign, aircraft_type: p.aircraft_type, registration: p.registration, operator: p.operator, category: p.category, cpa_km: p.cpa_km, altitude_ft: p.min_alt_ft, rarity_score: p.rarity_score, rarity_reasons: p.rarity_reasons, spotted_at_utc: p.spotted_at_utc, links: p.links });

/** Every flight is in exactly one of the three parts of the hour. */
const PARTS = { all: [0, Infinity, "in the next 60 minutes"], a: [0, 15, "in the next 15 minutes"], b: [15, 30, "in 15 to 30 minutes"], c: [30, Infinity, "in 30 to 60 minutes"] } as const;
type Part = keyof typeof PARTS;

export function Overview({ onOpen, goProfiles, notReady }: { onOpen: (p: PlaneSeed) => void; goProfiles: () => void; notReady?: React.ReactNode }) {
  const [win, setWin] = useState<Part>("all"), [full, setFull] = useState(false), [spin, setSpin] = useState(false), now = useTick(5000);
  const hour = useResource<HourRes>("/api/v7/me/next60", 30_000);
  useLive(Boolean(hour.data?.profile), () => { void hour.reload(); void passes.reload(); });
  const passes = useResource<{ items: PassRow[] }>(full ? "/api/v7/me/passes?limit=40" : "/api/v7/me/passes?limit=25&max_age_minutes=20", 30_000);
  const rows = useMemo(() => (hour.data?.rows ?? []).map((r) => ({ r, at: atOf(r) })).filter((x) => x.at > now).sort((a, b) => a.at - b.at), [hour.data, now]);
  const within = (p: Part) => rows.filter((x) => { const m = (x.at - now) / 60_000; return m > PARTS[p][0] && m <= PARTS[p][1]; });
  const shown = within(win);
  const seen = (passes.data?.items ?? []).filter((p) => full || now - Date.parse(p.spotted_at_utc) < 20 * 60_000);
  const prof = hour.data?.profile, next = rows[0];
  const refresh = async () => { setSpin(true); await Promise.all([hour.reload(), passes.reload()]); setSpin(false); };
  return (
    <>
      <PageHead title={next ? <>{next.r.callsign} in {eta((next.at - now) / 1000)}.</> : hour.loading ? "Checking your sky." : !hour.data ? "Your sky did not load." : !prof ? "Where should we look?" : hour.data.incomplete ? "Nothing followed right now." : "Quiet sky."}
        actions={<Button size="sm" onClick={() => void refresh()} busy={spin}>{spin ? null : <RefreshCw aria-hidden />}Refresh</Button>}>
        {next ? <>{typeName(next.r.aircraft_type) || next.r.aircraft_type || "Type not known"}, passing {km(next.r.closest_km)} from {prof?.name || "you"}{next.r.altitude_ft ? ` at ${feet(next.r.altitude_ft)}` : ""}.</> : !hour.data ? null : prof ? hour.data.incomplete ? null : <>Nothing is expected near {prof.name} in the next hour. This page checks again every 30 seconds.</> : "Add a place and we will list what is about to cross it."}
      </PageHead>
      {notReady}
      {hour.error ? <Note tone="warn">{hour.error}{hour.data ? " This is the last list we got." : ""}</Note> : hour.data?.incomplete ? <Note tone="warn">The forecast is not ready. For now you only see aircraft that your alerts already follow.</Note> : null}
      {hour.loading ? <Skeleton rows={1} height={320} /> : !hour.data ? null : !prof ? <Empty title="No active profile" action={<Button variant="sign" onClick={goProfiles}>Create a profile</Button>}>A profile is a place, a radius and the aircraft you want to hear about.</Empty> : <>
        <HourChart items={rows.map((x) => ({ key: x.r.id, callsign: x.r.callsign, type: x.r.aircraft_type, category: x.r.category, at: x.at, closest: x.r.closest_km, confidence: x.r.confidence }))} radius={prof.radius_km} onPick={(k) => { const h = rows.find((x) => x.r.id === k); if (h) onOpen(seedOf(h.r)); }} />
        <div className="list-h"><h2>Coming up</h2><Segmented label="Minutes from now" value={win} onChange={setWin} options={[{ id: "all", label: "All", count: rows.length }, { id: "a", label: "0–15", count: within("a").length }, { id: "b", label: "15–30", count: within("b").length }, { id: "c", label: "30–60 min", count: within("c").length }]} /></div>
        {shown.length ? <ul className="flights">{shown.map(({ r, at }) => <li key={r.id}><button type="button" onClick={() => onOpen(seedOf(r))}>
          <PlaneGlyph type={r.aircraft_type} category={r.category} size={38} heading={r.heading_deg ?? 0} />
          <span className="fl-id"><b className="mono">{r.callsign}</b><span>{typeName(r.aircraft_type) || (/^(aircraft|unknown)?$/i.test(r.aircraft_type) ? "Type not known" : r.aircraft_type)}{r.operator ? `, ${r.operator}` : ""}</span></span>
          <span className="fl-n"><b className="num">{eta((at - now) / 1000)}</b><span>{clock(new Date(at).toISOString())}</span></span>
          <span className="fl-n"><b className="num">{km(r.closest_km)}</b><span>closest</span></span>
          <span className="fl-n opt"><b className="num">{feet(r.altitude_ft)}</b><span>height</span></span>
          <span className="fl-c"><span className={`tag ${/high|confirmed/i.test(r.confidence) ? "go" : /low/i.test(r.confidence) ? "" : "edge"}`}>{r.confidence || "Estimate"}</span></span>
        </button></li>)}</ul> : <Empty title={`Nothing ${PARTS[win][2]}`}>{rows.length ? `${plural(rows.length, "aircraft", "aircraft")} at another time in this hour.` : "The list fills in as flights come within reach."}</Empty>}
      </>}
      {hour.data?.own_sky ? <OwnSky /> : null}
      <div className="list-h"><h2>{full ? "Passes recorded" : "Just passed"}</h2><Segmented label="Pass history" value={full ? "all" : "now"} onChange={(v) => setFull(v === "all")} options={[{ id: "now", label: "Last 20 min" }, { id: "all", label: "History" }]} /></div>
      {passes.error && passes.error !== hour.error ? <Note tone="warn">{passes.error}</Note> : null}
      {passes.loading ? <Skeleton rows={3} /> : !passes.data ? null : seen.length ? <ul className="flights past">{seen.map((p) => <li key={p.id}><button type="button" onClick={() => onOpen(seedOfPass(p))}>
        <PlaneGlyph type={p.aircraft_type} category={p.category} size={32} />
        <span className="fl-id"><b className="mono">{p.callsign || p.icao_hex.toUpperCase()}</b><span>{typeName(p.aircraft_type) || p.aircraft_type || p.category}</span></span>
        <span className="fl-n"><b className="num">{clock(p.spotted_at_utc)}</b><span>{ago(p.spotted_at_utc)}</span></span>
        <span className="fl-n"><b className="num">{km(p.cpa_km)}</b><span>closest</span></span>
        <span className="fl-n opt"><b className="num">{feet(p.min_alt_ft)}</b><span>height</span></span>
        <span className="fl-c"><span className={p.rarity_score >= 60 ? "loc" : "tag"}>Rarity {p.rarity_score}</span></span>
      </button></li>)}</ul> : <Empty title={full ? "No passes yet" : "No passes in the last 20 minutes"}>{full ? "The first aircraft your profile catches will show up here." : "Switch to History for older ones."}</Empty>}
    </>
  );
}
