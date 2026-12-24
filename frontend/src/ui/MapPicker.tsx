import { useEffect, useRef } from "react";
import L from "leaflet";
import "leaflet/dist/leaflet.css";

const ICON = L.divIcon({ className: "", html: '<div class="pin"></div>', iconSize: [22, 22], iconAnchor: [11, 11] });
/** Click or drag to choose a place. Without a position it shows the world and waits. */
export function MapPicker({ lat, lon, radius, onPick, wheel = true }: { lat: number | null; lon: number | null; radius: number; wheel?: boolean; onPick: (lat: number, lon: number) => void }) {
  const box = useRef<HTMLDivElement>(null), map = useRef<L.Map | null>(null), pin = useRef<L.Marker | null>(null), ring = useRef<L.Circle | null>(null), pick = useRef(onPick), last = useRef(""), wait = useRef(false);
  // A box that is not laid out yet has no size to fit the circle into, so that waits for the first real size.
  const fit = () => { const m = map.current, r = ring.current; if (!m || !r) return; const s = m.getSize(); wait.current = s.x < 80 || s.y < 80; if (!wait.current) m.fitBounds(r.getBounds(), { padding: [18, 18], animate: false }); };
  pick.current = onPick;
  useEffect(() => {
    const m = L.map(box.current!, { scrollWheelZoom: false, worldCopyJump: true }).setView([30, 10], 2);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 18, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>' }).addTo(m);
    const send = (p: L.LatLng) => { const w = p.wrap(), a = +w.lat.toFixed(5), o = +w.lng.toFixed(5); last.current = `${a},${o}`; pick.current(a, o); };
    m.on("click", (e) => send(e.latlng));
    // In the scrolling setup the wheel must keep moving the page, so zoom stays on the buttons there.
    if (wheel) m.on("focus", () => m.scrollWheelZoom.enable()); m.on("blur", () => m.scrollWheelZoom.disable());
    pin.current = L.marker([0, 0], { icon: ICON, draggable: true, keyboard: true, title: "Your place" }).on("dragend", () => send(pin.current!.getLatLng()));
    ring.current = L.circle([0, 0], { radius: 1000, color: "#143ee8", weight: 2, fillOpacity: 0.12, interactive: false });
    map.current = m;
    const ro = new ResizeObserver(() => { m.invalidateSize(); if (wait.current) fit(); }); ro.observe(box.current!);
    return () => { ro.disconnect(); m.remove(); map.current = null; };
  }, []);
  useEffect(() => {
    const m = map.current; if (!m || !pin.current || !ring.current) return;
    if (lat === null || lon === null) { pin.current.remove(); ring.current.remove(); return; }
    pin.current.setLatLng([lat, lon]).addTo(m); ring.current.setLatLng([lat, lon]).setRadius(radius * 1000).addTo(m);
    if (last.current !== `${lat},${lon}` || !m.getBounds().contains(ring.current.getBounds())) fit();
    last.current = `${lat},${lon}`;
  }, [lat, lon, radius]);
  return <div ref={box} className="map" aria-label="Map. Click to set your place." />;
}
/** Browser position as a promise with readable errors. */
export function whereAmI(): Promise<GeolocationPosition> {
  return new Promise((ok, no) => {
    if (!window.isSecureContext) return no(new Error("Browsers only share your position over HTTPS. Click the map instead."));
    if (!navigator.geolocation) return no(new Error("This browser cannot share a position. Click the map instead."));
    navigator.geolocation.getCurrentPosition(ok, (e) => no(new Error(e.code === 1 ? "Location is blocked for this site. Allow it in the browser settings or click the map." : "Your position could not be found. Click the map instead.")), { enableHighAccuracy: true, timeout: 15_000, maximumAge: 60_000 });
  });
}
