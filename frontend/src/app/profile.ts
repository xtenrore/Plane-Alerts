import type { FilterCfg, Profile, Rules } from "./types";
export const ALL = "All Aircraft";
export interface Draft { name: string; lat: string; lon: string; radius: string; minAlt: string; maxAlt: string; minElev: string; notify: boolean; filter: FilterCfg; airlines: string[]; byType: Record<string, string[]>; poor: "suppress" | "alert_with_warning"; mode: string; every: string; receiver: boolean }
const s = (v: number | null | undefined) => (v === null || v === undefined ? "" : String(v));
export const toDraft = (p?: Profile): Draft => ({
  name: p?.name ?? "Home", lat: s(p?.latitude), lon: s(p?.longitude), radius: s(p?.radius_km ?? 15), minAlt: s(p?.min_alt_ft), maxAlt: s(p?.max_alt_ft), minElev: s(p?.min_elevation_deg), notify: p?.notifications_enabled ?? true,
  filter: p?.filter ? { selected_categories: [...p.filter.selected_categories], custom_aircraft: [...p.filter.custom_aircraft], disabled_types: [...p.filter.disabled_types] } : { selected_categories: [ALL], custom_aircraft: [], disabled_types: [] },
  airlines: [...(p?.rules?.excluded_airlines ?? [])], byType: { ...(p?.rules?.excluded_airlines_by_type ?? {}) }, poor: p?.rules?.poor_conditions_mode === "suppress" ? "suppress" : "alert_with_warning", mode: p?.location_mode || "fixed", every: s(p?.location_interval_minutes ?? 5), receiver: p?.rules?.use_receiver !== false,
});
export const num = (v: string) => (v.trim() === "" ? null : Number(v.replace(",", ".")));
/** A height. "10,000", "10.000" and "10 000" are all ten thousand feet. */
export const height = (v: string) => (/^\d{1,3}([.,'’\s]\d{3})+$/.test(v.trim()) ? Number(v.replace(/\D/g, "")) : num(v));
export function problem(d: Draft): string {
  const lat = num(d.lat), lon = num(d.lon), r = num(d.radius), lo = height(d.minAlt), hi = height(d.maxAlt), el = num(d.minElev);
  if (!d.name.trim()) return "Give the profile a name";
  if (lat === null || lon === null) return "Choose a place on the map";
  if (!(Math.abs(lat) <= 90) || !(Math.abs(lon) <= 180)) return "The coordinates are out of range";
  if (r === null || !(r >= 1 && r <= 250)) return "Radius must be 1 to 250 km";
  for (const a of [lo, hi]) if (a !== null && !(a >= 0 && a <= 65000)) return "Heights must be 0 to 65,000 ft";
  if (lo !== null && hi !== null && lo > hi) return "The lowest height is above the highest";
  if (el !== null && !(el >= 0 && el <= 90)) return "Angle must be 0 to 90 degrees";
  if (!d.filter.selected_categories.length && !d.filter.custom_aircraft.length) return "Pick at least one group or type";
  const n = num(d.every); if (d.mode === "live" && (n === null || !(n >= 1 && n <= 60))) return "The interval must be 1 to 60 minutes";
  return "";
}
export function payload(d: Draft, old?: Rules) {
  const alt = (v: string) => { const n = height(v); return n === null ? null : Math.round(n); };
  return {
    name: d.name.trim(), latitude: num(d.lat), longitude: num(d.lon), radius_km: num(d.radius), min_alt_ft: alt(d.minAlt), max_alt_ft: alt(d.maxAlt), min_elevation_deg: num(d.minElev), notifications_enabled: d.notify, filter: d.filter,
    rules: { ...(old ?? {}), excluded_airlines: d.airlines, excluded_airlines_by_type: d.byType, poor_conditions_mode: d.poor, use_receiver: d.receiver },
  };
}
export const PRESETS: { id: string; label: string; cats: string[] }[] = [
  { id: "all", label: "Everything", cats: [ALL] }, { id: "enthusiast", label: "The interesting ones", cats: ["Military", "Large Airliners", "Cargo", "Government", "Experimental"] },
  { id: "mil", label: "Military and government", cats: ["Military", "Government"] }, { id: "heavy", label: "Heavies and cargo", cats: ["Large Airliners", "Cargo"] }, { id: "biz", label: "Business jets", cats: ["Business Jets", "VIP Aircraft"] },
];
export const CAT_TYPE: Record<string, string> = { "All Aircraft": "A20N", Military: "C17", "Large Airliners": "A388", Cargo: "A124", "Business Jets": "GLF6", Helicopters: "EC35", Government: "B752", Experimental: "B52", "VIP Aircraft": "A318" };
