import { useEffect, useMemo, useState } from "react";
import { ArrowUpRight, Copy, Moon, Sun } from "lucide-react";
import { apiGet, copyToClipboard } from "@/lib/api";
import { eta, feet, int, km, stamp } from "@/lib/format";
import { shapeFor, typeName } from "@/lib/silhouette";
import { Button, Dialog, PlaneGlyph, useNotify } from "@/ui/kit";
import { TrackerWarning } from "./EstimatedPath";
import type { PlaneSeed } from "./types";
import { useTick } from "./useResource";

const clean = <T extends object>(o: T): Partial<T> => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== null && v !== undefined && v !== "")) as Partial<T>;
export function planeLinks(p: PlaneSeed) {
  const cs = (p.callsign || "").trim(), hex = (p.icao_hex || "").toLowerCase(), reg = (p.registration || "").trim();
  const known = cs && cs.toLowerCase() !== hex;
  const globe = (h: string) => hex ? `https://${h}/?icao=${hex}` : known ? `https://${h}/?find_callsign=${encodeURIComponent(cs)}` : "";
  return [
    ["Flightradar24", p.links?.flightradar24 || (known ? `https://www.flightradar24.com/${encodeURIComponent(cs)}` : reg ? `https://www.flightradar24.com/data/aircraft/${encodeURIComponent(reg.toLowerCase())}` : "")],
    ["adsb.fi", p.links?.adsb_fi || globe("globe.adsb.fi")], ["adsb.lol", p.links?.adsb_lol || globe("globe.adsb.lol")],
  ].filter(([, u]) => u) as [string, string][];
}

interface Sky { light: string; dark: boolean; weather: string }
export function PlaneInfo({ seed, onClose }: { seed: PlaneSeed | null; onClose: () => void }) {
  const [more, setMore] = useState<PlaneSeed>({}), [sky, setSky] = useState<Sky | null>(null), [ask, setAsk] = useState<[string, string] | null>(null), notify = useNotify(), now = useTick(1000);
  useEffect(() => {
    setMore({}); if (!seed) return;
    const q = new URLSearchParams(); if (seed.pass_id) q.set("pass_id", seed.pass_id); if (seed.icao_hex) q.set("icao_hex", seed.icao_hex); if (seed.callsign) q.set("callsign", seed.callsign);
    if (!q.size) return;
    let on = true;
    apiGet<{ plane?: PlaneSeed & { eta_seconds?: number | null; min_alt_ft?: number | null } }>(`/api/v7/me/plane-info?${q}`).then((r) => {
      if (!on || !r.plane) return;
      const { eta_seconds, min_alt_ft, ...p } = r.plane;
      setMore(clean({ ...p, altitude_ft: p.altitude_ft ?? min_alt_ft, at: eta_seconds ? Date.now() + eta_seconds * 1000 : undefined }));
    }).catch(() => { /* the seed is enough */ });
    return () => { on = false; };
  }, [seed]);
  const p = useMemo<PlaneSeed>(() => ({ ...more, ...clean(seed || {}), at: more.at ?? seed?.at, links: { ...clean(seed?.links || {}), ...clean(more.links || {}) } }), [seed, more]);
  // Light and weather for the moment of the pass. An estimate that moves by a few seconds does not ask again.
  const moment = p.at ?? (p.spotted_at_utc ? Date.parse(p.spotted_at_utc) : 0), minute = seed && moment ? Math.round(moment / 60_000) : 0;
  useEffect(() => { setSky(null); setAsk(null); }, [seed]);
  useEffect(() => {
    if (!minute) return;
    const q = new URLSearchParams({ at: new Date(minute * 60_000).toISOString() }); if (p.altitude_ft) q.set("altitude_ft", String(Math.round(p.altitude_ft))); if (seed?.pass_id) q.set("pass_id", seed.pass_id);
    let on = true;
    apiGet<Sky>(`/api/v7/me/sky?${q}`).then((r) => { if (on) setSky(r); }).catch(() => { /* the rest of the page does not need it */ });
    return () => { on = false; };
  }, [seed, minute]);
  if (!seed) return null;
  const left = p.at ? (p.at - now) / 1000 : null, s = shapeFor(p.aircraft_type, p.category), name = typeName(p.aircraft_type);
  const facts: [string, string][] = [
    ["Closest to you", km(p.cpa_km)], ["Height", feet(p.altitude_ft)], ["Ground speed", p.ground_speed_kt ? `${int(p.ground_speed_kt)} kt` : ""], ["Registration", p.registration || ""], ["Operator", p.operator || ""], ["Category", p.category || ""],
    ["ICAO address", p.icao_hex?.toUpperCase() || ""], [left !== null && left > 0 ? "Last seen here" : "Seen", p.spotted_at_utc ? stamp(p.spotted_at_utc) : ""], ["Confidence", p.confidence || ""], ["Based on", p.source_detail || ""],
  ];
  return (
    <Dialog open onClose={onClose} kind="sheet" title={<span className="mono">{p.callsign || p.registration || p.icao_hex?.toUpperCase() || "Aircraft"}</span>} sub={name || (/^(aircraft|unknown)?$/i.test(p.aircraft_type || "") ? "Type not known" : p.aircraft_type)}>
      <div className="pi-art"><PlaneGlyph type={p.aircraft_type} category={p.category} size={210} /><span>{name ? `${s.span.toFixed(1)} m wide, ${s.len.toFixed(1)} m long` : "Outline is approximate"}</span></div>
      {left !== null ? <p className="pi-eta" aria-live="off">{left > 0 ? <>Closest in <b className="num">{eta(left)}</b></> : "It has passed its closest point."}</p> : null}
      {sky?.light ? <p className="pi-sky"><span className={`tag${sky.dark ? " night" : ""}`}>{sky.light === "Daylight" ? <Sun aria-hidden /> : <Moon aria-hidden />}{sky.light}</span>{sky.weather ? <span className="tag">{sky.weather}{left !== null && left > 900 ? " now" : ""}</span> : null}</p> : null}
      {p.rarity_score ? <div className="pi-rare"><span className={p.rarity_score >= 60 ? "loc" : "tag"}>Rarity {p.rarity_score}</span>{p.rarity_reasons?.length ? <p>{p.rarity_reasons.join(". ")}.</p> : null}</div> : null}
      <dl className="facts">{facts.filter(([, v]) => v && v !== "–").map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>
      <div className="pi-links">{planeLinks(p).map(([k, u]) => <a key={k} className="btn line" href={u} target="_blank" rel="noreferrer" onClick={seed.next60 ? (e) => { e.preventDefault(); setAsk([k, u]); } : undefined}>{k}<ArrowUpRight aria-hidden /></a>)}
        <Button variant="bare" onClick={async () => { const t = [p.callsign, p.registration, p.icao_hex?.toUpperCase(), p.aircraft_type].filter(Boolean).join(" "); (await copyToClipboard(t)) ? notify("success", "Copied") : notify("error", "Copying is blocked in this browser."); }}><Copy aria-hidden />Copy details</Button></div>
      <TrackerWarning plane={p} link={ask} onClose={() => setAsk(null)} />
    </Dialog>
  );
}
