import { useEffect, useRef, useState } from "react";
import { ArrowUpRight } from "lucide-react";
import L from "leaflet";
import "leaflet/dist/leaflet.css";
import { apiGet } from "@/lib/api";
import { errText, km } from "@/lib/format";
import { Button, Dialog } from "@/ui/kit";
import type { PlaneSeed } from "./types";

interface Place { latitude: number; longitude: number }
interface Estimate { callsign: string; in_air: boolean; position: (Place & { heading_deg: number | null; altitude_ft: number | null }) | null; path: [number, number][]; closest: (Place & { km: number; at: string }) | null; basis: string; place: Place & { radius_km: number } }
const clock = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const mark = (cls: string, body = "") => L.divIcon({ className: "", html: `<div class="${cls}">${body}</div>`, iconSize: [30, 30], iconAnchor: [15, 15] });

function PathMap({ e }: { e: Estimate }) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const m = L.map(box.current!, { scrollWheelZoom: false }), home: [number, number] = [e.place.latitude, e.place.longitude];
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 18, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>' }).addTo(m);
    L.circle(home, { radius: e.place.radius_km * 1000, color: "#143ee8", weight: 2, fillOpacity: .1, interactive: false }).addTo(m);
    L.marker(home, { icon: mark("pin"), interactive: false, keyboard: false }).addTo(m);
    // A wide pale line under the dashes keeps the way readable on light and dark maps.
    L.polyline(e.path, { color: "#fff", weight: 9, opacity: .9, interactive: false }).addTo(m);
    L.polyline(e.path, { color: "#0b0d10", weight: 4, dashArray: "2 9", interactive: false }).addTo(m);
    const next = e.path[1], here = e.position ? ([e.position.latitude, e.position.longitude] as [number, number]) : e.path[0];
    const turn = e.position?.heading_deg ?? (Math.atan2((next[1] - here[1]) * Math.cos(here[0] * Math.PI / 180), next[0] - here[0]) * 180) / Math.PI;
    if (e.position) L.marker(here, { interactive: false, keyboard: false, icon: mark("ep-plane", `<svg viewBox="0 0 24 24" style="rotate:${turn}deg" aria-hidden="true"><path d="M12 1.5c-1 0-1.6 1.2-1.6 3v4.6L2 14.2v2l8.4-2.3v4.8l-2.3 1.7v1.6l3.9-1 3.9 1v-1.6l-2.3-1.7v-4.8L22 16.2v-2l-8.4-5.1V4.5c0-1.8-.6-3-1.6-3z"/></svg>`) }).addTo(m);
    if (e.closest) L.marker([e.closest.latitude, e.closest.longitude], { interactive: false, keyboard: false, icon: mark("ep-near") }).addTo(m);
    // The circle knows its own bounds only once the map has a view, so they are worked out here.
    const all = L.latLng(home).toBounds(e.place.radius_km * 2000).extend(L.latLngBounds(e.path)); let done = false;
    const fit = () => { m.invalidateSize(); const s = m.getSize(); if (!done && s.x > 80 && s.y > 80) { done = true; m.fitBounds(all, { padding: [22, 22], animate: false }); } };
    m.fitBounds(all, { animate: false });
    const ro = new ResizeObserver(fit); ro.observe(box.current!);
    return () => { ro.disconnect(); m.remove(); };
  }, [e]);
  return <div ref={box} className="map ep-map" role="img" aria-label={`Map of the estimated path of ${e.callsign || "this flight"} past your place`} />;
}

/** Asks before a tracker opens for a flight that may not have taken off, and shows our own estimate instead. */
export function TrackerWarning({ plane, link, onClose }: { plane: PlaneSeed; link: [string, string] | null; onClose: () => void }) {
  const [show, setShow] = useState(false), [e, setE] = useState<Estimate | null>(null), [bad, setBad] = useState(""), [again, setAgain] = useState(0);
  useEffect(() => { setShow(false); setE(null); setBad(""); }, [link]);
  useEffect(() => {
    if (!show) return;
    const q = new URLSearchParams(); if (plane.callsign) q.set("callsign", plane.callsign); if (plane.icao_hex) q.set("icao_hex", plane.icao_hex); if (plane.at) q.set("at", new Date(plane.at).toISOString()); if (plane.cpa_km != null) q.set("closest_km", String(plane.cpa_km));
    let on = true; setBad("");
    apiGet<Estimate>(`/api/v7/me/estimated-path?${q}`).then((r) => { if (on) setE(r); }).catch((x) => { if (on) setBad(errText(x, "The path could not be loaded.")); });
    return () => { on = false; };
  }, [show, again]);
  if (!link) return null;
  const [name, url] = link, open = (cls: string) => <a className={`btn ${cls} wide`} href={url} target="_blank" rel="noreferrer" onClick={onClose}>Open {name} anyway<ArrowUpRight aria-hidden /></a>;
  if (!show) return (
    <Dialog open onClose={onClose} title="Warning">
      <p className="ep-ask">The flight may not be in the air now. Would you like to see our estimated path of the plane?</p>
      <div className="ep-choices"><Button variant="pick" size="lg" wide data-first onClick={() => setShow(true)}>Show estimated path</Button>{open("line")}<Button variant="bare" wide onClick={onClose}>Cancel</Button></div>
    </Dialog>
  );
  return (
    <Dialog open onClose={onClose} wide title="Estimated path" sub={plane.callsign || undefined}>
      {bad ? <div className="empty"><b>No path yet</b><p>{bad}</p><Button onClick={() => setAgain((n) => n + 1)}>Try again</Button></div>
        : !e ? <div className="map ep-map ep-wait" role="status">Working out the path</div>
        : e.path.length < 2 ? <div className="empty"><b>No path to show</b><p>{e.in_air ? "It is in the air, but we have not recorded this flight often enough to draw its way." : "It is not in the air, and we have not recorded this flight often enough to draw its way."}</p></div>
        : <><PathMap e={e} />
          <dl className="facts ep-facts">{e.closest ? <><div><dt>Closest to you</dt><dd>{km(e.closest.km)}</dd></div><div><dt>Around</dt><dd>{clock(e.closest.at)}</dd></div></> : null}<div><dt>Now</dt><dd>{e.in_air ? "In the air" : "Not seen in the air"}</dd></div></dl>
          <p className="ep-basis">{e.basis}. The real path can differ.</p></>}
      <div className="ep-choices">{open("line")}</div>
    </Dialog>
  );
}
