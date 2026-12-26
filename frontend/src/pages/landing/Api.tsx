import { API, API_SHOWN } from "@/lib/api";
import { useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ArrowRight } from "lucide-react";
import { openDoors } from "@/lib/doors";
import { feet } from "@/lib/format";
import { clamp, smooth, useScrub, useStill } from "@/lib/scrub";

interface Row { icao_hex: string; callsign: string; aircraft_type: string; distance_km: number; altitude_ft: number | null }
type Reply = { ok: true; lat: string; lon: string; rows: Row[]; ms: number } | { ok: false; text: string };

/** A sheet of blue that starts as a slot in the page and opens to the full window as you scroll. */
export function Api() {
  const box = useRef<HTMLElement>(null), sheet = useRef<HTMLDivElement>(null), inner = useRef<HTMLDivElement>(null), still = useStill(), nav = useNavigate();
  const [lat, setLat] = useState("0"), [lon, setLon] = useState("0"), [busy, setBusy] = useState(false), [rep, setRep] = useState<Reply | null>(null);
  useScrub(box, (y, vh) => {
    const k = smooth(clamp((y + vh * 0.75) / (vh * 0.95))), W = innerWidth, m = 1 - k;
    sheet.current!.style.clipPath = m < 0.002 ? "none" : `inset(${m * 40}% ${m * (W < 760 ? 16 : 32)}% ${m * 40}% ${m * (W < 760 ? 16 : 32)}% round ${m * 28}px)`;
    inner.current!.style.transform = `translate3d(0,${m * 60}px,0) scale(${0.86 + 0.14 * k})`; inner.current!.style.opacity = String(clamp((k - 0.35) / 0.45));
  }, !still);
  const ask = async (e: React.FormEvent) => {
    e.preventDefault(); const a = Number(lat), o = Number(lon);
    if (!lat.trim() || !lon.trim() || !(Math.abs(a) <= 90) || !(Math.abs(o) <= 180)) { setRep({ ok: false, text: "Latitude goes from -90 to 90 and longitude from -180 to 180." }); return; }
    setBusy(true); const t = performance.now();
    try {
      const r = await fetch(`${API}/api/v1/overhead?lat=${a}&lon=${o}&radius_km=50`, { headers: { Accept: "application/json" } }), b = await r.json();
      setRep(r.ok ? { ok: true, lat: String(a), lon: String(o), rows: b.aircraft ?? [], ms: performance.now() - t } : { ok: false, text: r.status === 429 ? "Too many requests from your address. Wait a minute and try again." : b.detail?.message || "The server could not answer that one." });
    } catch { setRep({ ok: false, text: "The request did not reach the server." }); } finally { setBusy(false); }
  };
  const url = `${API_SHOWN}/api/v1/overhead?lat=${encodeURIComponent(lat.trim() || "0")}&lon=${encodeURIComponent(lon.trim() || "0")}`;
  return (
    <section ref={box} className="api2" id="api" aria-label="API">
      <div className="api2-pin"><div className="api2-sheet" ref={sheet}><div className="api2-in" ref={inner}>
        <div className="api2-l"><h2>Build your own window on it.</h2><p>Live positions, the next hour, aircraft, routes and daylight for any place, as plain JSON. 120 requests a minute, on the house.</p>
          <button type="button" className="api2-go" onClick={(e) => void openDoors(e.currentTarget, () => nav("/developers"))}><span>Open the API</span><ArrowRight aria-hidden /></button></div>
        <div className="api2-r"><form onSubmit={ask}><p>What is overhead at</p><label><span>Latitude</span><input value={lat} onChange={(e) => setLat(e.target.value)} inputMode="text" autoComplete="off" /></label><label><span>Longitude</span><input value={lon} onChange={(e) => setLon(e.target.value)} inputMode="text" autoComplete="off" /></label><button type="submit" disabled={busy}>{busy ? "Asking" : "Ask"}</button></form>
          <code className="api2-url" tabIndex={0}>curl "{url}"</code>
          <div className="api2-out" aria-live="polite">{!rep ? <p>Type a place you know, or ask about 0, 0.</p> : !rep.ok ? <p>{rep.text}</p> : rep.rows.length ? <ul>{rep.rows.slice(0, 4).map((r) => <li key={r.icao_hex}><b>{r.callsign || r.icao_hex}</b><span>{r.aircraft_type || "type unknown"}</span><span>{r.distance_km.toFixed(1)} km</span><span>{feet(r.altitude_ft)}</span></li>)}</ul> : Number(rep.lat) === 0 && Number(rep.lon) === 0 ? <p>Nothing. That is open ocean off West Africa, so it often is. Try somewhere you know.</p> : <p>Nothing is flying within 50 km of there right now, as far as receivers can see.</p>}</div></div>
      </div></div></div>
    </section>
  );
}
