export interface Flight { callsign: string; icao_hex: string; registration: string; aircraft_type: string; operator: string; category: string; is_military: boolean; is_gov: boolean; rarity_score: number; cpa_km: number | null; min_alt_ft: number | null; spotted_at_utc: string }
export interface Leader { rank: number; node_id: string; display_handle: string; station_name: string; region_label: string; receiver_type: string; app_version: string; is_online: boolean; score: number; uptime_hours: number; current_streak_days: number; total_aircraft_tracked: number; total_passes_detected: number; total_rare_passes: number }
export interface Board { summary: { total_hosters: number; online_nodes: number; total_aircraft_tracked: number; total_passes_detected: number; total_rare_passes: number; total_uptime_hours: number }; leaders: Leader[]; recent_flights?: Flight[] }

/** The log stores one row per profile, so the same aircraft can appear several times within minutes. Keep its closest pass. */
export function distinct(rows: Flight[]): Flight[] {
  const out: Flight[] = [];
  for (const f of rows) {
    const t = Date.parse(f.spotted_at_utc);
    const i = out.findIndex((o) => o.icao_hex === f.icao_hex && Math.abs(Date.parse(o.spotted_at_utc) - t) < 20 * 60_000);
    if (i < 0) out.push(f);
    else if ((f.cpa_km ?? 999) < (out[i].cpa_km ?? 999)) out[i] = f;
  }
  return out;
}
