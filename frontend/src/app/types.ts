export interface PlaneLinks { flightradar24?: string; adsb_fi?: string; adsb_lol?: string }
export interface FilterCfg { selected_categories: string[]; custom_aircraft: string[]; disabled_types: string[] }
export interface CategoryItem { name: string; description: string; sample_codes: string[]; total_codes: number }
export interface Rules { excluded_airlines?: string[]; excluded_airlines_by_type?: Record<string, string[]>; custom_predicates?: Record<string, unknown>[]; poor_conditions_mode?: "suppress" | "alert_with_warning"; is_custom_profile?: boolean; custom_summary?: string[]; use_receiver?: boolean; [k: string]: unknown }
export interface Profile {
  id: string; name: string; is_active: boolean; latitude: number | null; longitude: number | null; radius_km: number;
  min_alt_ft: number | null; max_alt_ft: number | null; min_elevation_deg: number | null; notifications_enabled: boolean;
  location_mode?: string; location_interval_minutes?: number; filter?: FilterCfg; rules?: Rules;
}
export interface ProfilesRes { profiles: Profile[]; available_categories: string[]; category_catalog: CategoryItem[]; receiver?: { heard: boolean } | null }
export interface PushSub { id: string; device_label: string; platform: string; browser: string; is_active: number; last_push_at: string | null; last_error: string }
export interface TelegramLink { linked: boolean; enabled: boolean; link?: { telegram_username?: string; telegram_user_id?: number } | null }
export interface Rarity { preset: string; min_rarity_score: number; categories: string[]; always_rare_types: string[]; always_rare_prefixes: string[]; ignore_types: string[]; novelty_window_days: number }
export interface Summary { enabled: boolean; send_local_time: string; timezone: string; deliver_push: boolean; deliver_email: boolean; max_planes: number; include_ai_narrative: boolean; last_sent_local_date: string | null }
export interface SummaryArchive { id: string; local_date: string; plane_count: number; ai_narrative: string; push_status: string; email_status: string; top_planes: { callsign: string; aircraft_type: string; local_time: string; rarity_score: number; rarity_reasons: string[] }[] }
export interface PassRow { id: string; icao_hex: string; callsign: string; registration?: string; aircraft_type: string; operator?: string; category: string; cpa_km: number | null; min_alt_ft: number | null; max_elevation_deg?: number | null; rarity_score: number; rarity_reasons: string[]; spotted_at_utc: string; links?: PlaneLinks }
export interface HourRow {
  id: string; callsign: string; icao_hex: string; aircraft_type: string; registration: string; operator: string; category: string; minutes: number; eta_seconds: number;
  closest_km: number | null; altitude_ft: number | null; ground_speed_kt: number | null; heading_deg: number | null; confidence: string; source: string; source_detail: string;
  stage: string; history_days: number; predicted_cpa_at: string; links?: PlaneLinks;
}
export interface HourRes { generated_at: string; profile: { id: string; name: string; latitude: number; longitude: number; radius_km: number } | null; rows: HourRow[]; count: number; /** Only what the alerts follow is known. */ incomplete?: boolean; /** Keys of their own have brought a picture. */ own_sky?: boolean }
export interface NodeRow { id: string; node_name: string; lan_url: string; exposure_mode: string; is_online: number; display_handle: string; region_label: string; public_opt_in: number; score: number; total_passes_detected: number; total_rare_passes: number }
export interface EmailProvider { id: string; name: string; provider_type: string; enabled: boolean; from_email: string; has_secrets: boolean; last_error: string }
/** What the plane sheet needs. Rows, deep links and push messages are all turned into this. */
export interface PlaneSeed {
  pass_id?: string; icao_hex?: string; callsign?: string; aircraft_type?: string; registration?: string; operator?: string; category?: string; cpa_km?: number | null; altitude_ft?: number | null;
  ground_speed_kt?: number | null; at?: number | null; rarity_score?: number | null; rarity_reasons?: string[]; stage?: string; confidence?: string; source_detail?: string; links?: PlaneLinks; spotted_at_utc?: string;
  /** Set for rows of Next 60, which can still be on the ground. */ next60?: boolean;
}
