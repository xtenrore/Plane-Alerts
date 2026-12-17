import React, { useEffect } from "react";
import {
  ArrowUpRight,
  Clock,
  Compass03,
  Globe02,
  MarkerPin01,
  Plane,
  RefreshCw01,
  Signal02,
  Stars02,
  XClose,
} from "@untitledui/icons";
import { Badge, Button } from "@/components/base/ui-primitives";

export interface PlaneLinks {
  flightradar24: string;
  adsb_fi: string;
  adsb_lol: string;
}

export interface PlaneInfoData {
  pass_id?: string;
  icao_hex?: string;
  callsign: string;
  aircraft_type?: string;
  registration?: string;
  operator?: string;
  category?: string;
  is_military?: boolean;
  is_gov?: boolean;
  is_live?: boolean;
  stage?: string;
  confidence?: string;
  source?: string;
  source_detail?: string;
  cpa_km?: number | null;
  eta_seconds?: number | null;
  altitude_ft?: number | null;
  min_alt_ft?: number | null;
  ground_speed_kt?: number | null;
  heading_deg?: number | null;
  max_elevation_deg?: number | null;
  rarity_score?: number | null;
  rarity_reasons?: string[];
  spotted_at_utc?: string | null;
  predicted_cpa_at?: string | null;
  user_sighting_count?: number;
  links?: PlaneLinks;
}

function cleanToken(value?: string): string {
  return String(value || "")
    .trim()
    .toUpperCase()
    .replace(/[^A-Z0-9]/g, "")
    .slice(0, 24);
}

function cleanHex(value?: string): string {
  const raw = String(value || "")
    .trim()
    .toLowerCase();
  return /^[0-9a-f]{6}$/.test(raw) ? raw : "";
}

export function buildFallbackLinks(plane: PlaneInfoData): PlaneLinks {
  const hex = cleanHex(plane.icao_hex);
  const cs = cleanToken(plane.callsign);
  const reg = String(plane.registration || "")
    .trim()
    .toUpperCase()
    .replace(/[^A-Z0-9-]/g, "")
    .slice(0, 20);

  const fr24 =
    plane.links?.flightradar24 ||
    (cs && cs.toLowerCase() !== hex
      ? `https://www.flightradar24.com/${encodeURIComponent(cs)}`
      : reg
      ? `https://www.flightradar24.com/data/aircraft/${encodeURIComponent(reg)}`
      : "https://www.flightradar24.com/data");

  const adsbFi =
    plane.links?.adsb_fi ||
    (hex
      ? `https://globe.adsb.fi/?icao=${hex}`
      : cs
      ? `https://globe.adsb.fi/?find_callsign=${encodeURIComponent(cs)}`
      : "https://globe.adsb.fi/");

  const adsbLol =
    plane.links?.adsb_lol ||
    (hex
      ? `https://globe.adsb.lol/?icao=${hex}`
      : cs
      ? `https://globe.adsb.lol/?find_callsign=${encodeURIComponent(cs)}`
      : "https://globe.adsb.lol/");

  return {
    flightradar24: fr24,
    adsb_fi: adsbFi,
    adsb_lol: adsbLol,
  };
}

/** Crisp geometric Flightradar24 radar-sweep mark rendered inside the FR24 app button. */
function Flightradar24Icon({ className = "size-4 shrink-0" }: { className?: string }) {
  return (
    <svg viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
      <circle cx="12" cy="12" r="9.5" stroke="currentColor" strokeWidth="1.9" />
      <circle cx="12" cy="12" r="5.5" stroke="currentColor" strokeWidth="1.5" strokeOpacity="0.65" />
      <path d="M12 12L18.2 5.8" stroke="currentColor" strokeWidth="2.1" strokeLinecap="round" />
      <path d="M12 2.5A9.5 9.5 0 0 1 19.6 6.3L12 12V2.5Z" fill="currentColor" fillOpacity="0.28" />
      <circle cx="12" cy="12" r="1.8" fill="currentColor" />
    </svg>
  );
}

function formatEta(etaSeconds?: number | null): string {
  if (etaSeconds === null || etaSeconds === undefined) return "—";
  const s = Math.max(0, Math.round(etaSeconds));
  if (s < 60) return `${s}s`;
  const mins = Math.floor(s / 60);
  const rem = s % 60;
  return rem > 0 && mins < 10 ? `${mins}m ${rem}s` : `${mins} min`;
}

function formatLocalTimestamp(iso?: string | null): string {
  if (!iso) return "";
  try {
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return "";
    return dt.toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "";
  }
}

export function PlaneInfoDrawer({
  open,
  plane,
  loading,
  error,
  onClose,
  onRefresh,
}: {
  open: boolean;
  plane: PlaneInfoData | null;
  loading: boolean;
  error?: string;
  onClose: () => void;
  onRefresh?: () => void;
}) {
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open || !plane) return null;

  const links = buildFallbackLinks(plane);
  const altitudeFt = plane.altitude_ft ?? plane.min_alt_ft ?? null;
  const stageLabel = plane.is_live
    ? "Live Overhead"
    : plane.stage === "spotted"
    ? "Spotted Pass"
    : plane.source === "live"
    ? "Live Trajectory"
    : "Next 60 Forecast";

  const stageTone: "success" | "brand" | "warning" | "neutral" = plane.is_live || plane.source === "live"
    ? "success"
    : plane.stage === "spotted"
    ? "brand"
    : "warning";

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-end bg-[#040812]/70 backdrop-blur-xs sm:items-stretch"
      role="dialog"
      aria-modal="true"
      aria-label={`Plane info for ${plane.callsign || plane.icao_hex || "aircraft"}`}
      data-pa-plane-drawer="open"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex max-h-[90dvh] w-full flex-col overflow-hidden rounded-t-2xl border-t border-[#243754] bg-[#0b1324] text-[#eef4fb] shadow-2xl sm:max-h-none sm:h-full sm:max-w-md sm:rounded-none sm:border-t-0 sm:border-l">
        {/* Drawer Header */}
        <div className="flex items-start justify-between gap-3 border-b border-[#1d2e4a] bg-[#0e182d] px-5 py-4">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="flex size-8 shrink-0 items-center justify-center rounded-lg border border-[#264166] bg-[#10203a]">
                <Plane className="size-4 text-[#38bdf8]" aria-hidden="true" />
              </span>
              <h2 className="truncate font-mono text-xl font-bold tracking-tight text-[#eef4fb]">
                {plane.callsign || plane.icao_hex || "Unknown Aircraft"}
              </h2>
              {plane.aircraft_type && plane.aircraft_type !== "Unknown" ? (
                <Badge tone="neutral">{plane.aircraft_type}</Badge>
              ) : null}
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-1.5">
              <Badge tone={stageTone}>{stageLabel}</Badge>
              {plane.category ? <Badge tone="neutral">{plane.category}</Badge> : null}
              {plane.rarity_score !== null && plane.rarity_score !== undefined ? (
                <Badge tone={plane.rarity_score >= 75 ? "warning" : plane.rarity_score >= 55 ? "brand" : "neutral"}>
                  <Stars02 className="size-3" aria-hidden="true" />
                  Rarity {plane.rarity_score}/100
                </Badge>
              ) : null}
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1">
            {onRefresh ? (
              <button
                type="button"
                onClick={onRefresh}
                disabled={loading}
                aria-label="Refresh plane info"
                className="inline-flex size-8 items-center justify-center rounded-lg text-[#9cb3cc] hover:bg-[#17253d] hover:text-[#eef4fb] disabled:opacity-50 cursor-pointer"
              >
                <RefreshCw01 className={`size-4 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />
              </button>
            ) : null}
            <button
              type="button"
              onClick={onClose}
              aria-label="Close plane info"
              className="inline-flex size-8 items-center justify-center rounded-lg text-[#9cb3cc] hover:bg-[#17253d] hover:text-[#eef4fb] cursor-pointer"
            >
              <XClose className="size-4" aria-hidden="true" />
            </button>
          </div>
        </div>

        {/* Drawer Body */}
        <div className="flex-1 space-y-5 overflow-y-auto px-5 py-5">
          {loading ? (
            <div className="rounded-xl border border-[#1f3250] bg-[#0f1a30] px-3.5 py-2.5 text-xs text-[#9cb3cc]">
              Refreshing live ADS-B &amp; pass telemetry…
            </div>
          ) : null}
          {error ? (
            <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-200">
              {error}
            </div>
          ) : null}

          {/* External Flight Trackers — Prominent Action Bar */}
          <section className="space-y-2.5" aria-label="Open in flight trackers">
            <div className="text-[11px] font-semibold tracking-wider text-[#8ea7c4] uppercase">
              Track Live Flight
            </div>

            {/* Flightradar24 — Distinct Amber/Yellow App Universal Link */}
            <a
              href={links.flightradar24}
              target="_blank"
              rel="noopener noreferrer"
              data-pa-tracker="flightradar24"
              className="group flex w-full items-center justify-between gap-3 rounded-xl border border-[#fbbf24] bg-[#F5A623] px-4 py-3 text-sm font-bold text-[#09111f] shadow-md transition-colors hover:bg-[#FFB83D] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#fbbf24]"
            >
              <span className="flex min-w-0 items-center gap-2.5">
                <Flightradar24Icon className="size-5 shrink-0 text-[#09111f]" />
                <span className="truncate">Open in Flightradar24</span>
                <span className="rounded-md bg-[#09111f]/15 px-1.5 py-0.5 text-[10px] font-bold tracking-wide uppercase">
                  App
                </span>
              </span>
              <ArrowUpRight
                className="size-5 shrink-0 text-[#09111f] transition-transform duration-150 group-hover:translate-x-0.5 group-hover:-translate-y-0.5"
                aria-hidden="true"
              />
            </a>

            {/* ADSB.fi & ADSB.lol — Web Open Buttons */}
            <div className="grid grid-cols-2 gap-2.5">
              <a
                href={links.adsb_fi}
                target="_blank"
                rel="noopener noreferrer"
                data-pa-tracker="adsb_fi"
                className="group flex items-center justify-between gap-2 rounded-xl border border-[#38bdf8]/40 bg-[#0f223a] px-3.5 py-2.5 text-xs font-semibold text-[#bae6fd] transition-colors hover:border-[#38bdf8]/70 hover:bg-[#152f4f]"
              >
                <span className="flex min-w-0 items-center gap-2">
                  <Globe02 className="size-4 shrink-0 text-[#38bdf8]" aria-hidden="true" />
                  <span className="truncate">ADSB.fi</span>
                </span>
                <ArrowUpRight
                  className="size-4 shrink-0 text-[#7dd3fc] transition-transform duration-150 group-hover:translate-x-0.5 group-hover:-translate-y-0.5"
                  aria-hidden="true"
                />
              </a>

              <a
                href={links.adsb_lol}
                target="_blank"
                rel="noopener noreferrer"
                data-pa-tracker="adsb_lol"
                className="group flex items-center justify-between gap-2 rounded-xl border border-emerald-400/35 bg-[#0c2624] px-3.5 py-2.5 text-xs font-semibold text-[#a7f3d0] transition-colors hover:border-emerald-400/65 hover:bg-[#123632]"
              >
                <span className="flex min-w-0 items-center gap-2">
                  <Signal02 className="size-4 shrink-0 text-emerald-400" aria-hidden="true" />
                  <span className="truncate">ADSB.lol</span>
                </span>
                <ArrowUpRight
                  className="size-4 shrink-0 text-emerald-300 transition-transform duration-150 group-hover:translate-x-0.5 group-hover:-translate-y-0.5"
                  aria-hidden="true"
                />
              </a>
            </div>
          </section>

          {/* Primary Telemetry Grid */}
          <section aria-label="Flight telemetry">
            <div className="mb-2.5 text-[11px] font-semibold tracking-wider text-[#8ea7c4] uppercase">
              Pass &amp; Telemetry
            </div>
            <div className="grid grid-cols-2 gap-2.5">
              <div className="rounded-xl border border-[#1d2e4a] bg-[#0f1a2f] p-3">
                <div className="flex items-center gap-1.5 text-[11px] text-[#8ea7c4]">
                  <MarkerPin01 className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
                  Closest Pass (CPA)
                </div>
                <div className="mt-1 font-mono text-base font-bold text-[#eef4fb]">
                  {plane.cpa_km !== null && plane.cpa_km !== undefined ? `${plane.cpa_km.toFixed(1)} km` : "—"}
                </div>
              </div>

              <div className="rounded-xl border border-[#1d2e4a] bg-[#0f1a2f] p-3">
                <div className="flex items-center gap-1.5 text-[11px] text-[#8ea7c4]">
                  <Clock className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
                  {plane.eta_seconds !== null && plane.eta_seconds !== undefined ? "ETA to Pass" : "Spotted Time"}
                </div>
                <div className="mt-1 font-mono text-base font-bold text-[#eef4fb]">
                  {plane.eta_seconds !== null && plane.eta_seconds !== undefined
                    ? formatEta(plane.eta_seconds)
                    : formatLocalTimestamp(plane.spotted_at_utc || plane.predicted_cpa_at) || "—"}
                </div>
              </div>

              <div className="rounded-xl border border-[#1d2e4a] bg-[#0f1a2f] p-3">
                <div className="text-[11px] text-[#8ea7c4]">Altitude</div>
                <div className="mt-1 font-mono text-base font-bold text-[#eef4fb]">
                  {altitudeFt !== null ? `${altitudeFt.toLocaleString()} ft` : "—"}
                </div>
              </div>

              <div className="rounded-xl border border-[#1d2e4a] bg-[#0f1a2f] p-3">
                <div className="text-[11px] text-[#8ea7c4]">Ground Speed</div>
                <div className="mt-1 font-mono text-base font-bold text-[#eef4fb]">
                  {plane.ground_speed_kt !== null && plane.ground_speed_kt !== undefined
                    ? `${plane.ground_speed_kt} kt`
                    : "—"}
                </div>
              </div>

              {plane.max_elevation_deg !== null && plane.max_elevation_deg !== undefined ? (
                <div className="rounded-xl border border-[#1d2e4a] bg-[#0f1a2f] p-3">
                  <div className="text-[11px] text-[#8ea7c4]">Peak Sky Angle</div>
                  <div className="mt-1 font-mono text-base font-bold text-[#eef4fb]">
                    {plane.max_elevation_deg.toFixed(1)}°
                  </div>
                </div>
              ) : null}

              {plane.heading_deg !== null && plane.heading_deg !== undefined ? (
                <div className="rounded-xl border border-[#1d2e4a] bg-[#0f1a2f] p-3">
                  <div className="flex items-center gap-1.5 text-[11px] text-[#8ea7c4]">
                    <Compass03 className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
                    Heading
                  </div>
                  <div className="mt-1 font-mono text-base font-bold text-[#eef4fb]">{plane.heading_deg}°</div>
                </div>
              ) : null}
            </div>
          </section>

          {/* Aircraft Identity Details */}
          <section aria-label="Aircraft identity" className="rounded-xl border border-[#1d2e4a] bg-[#0f1a2f] p-4">
            <div className="mb-2.5 text-[11px] font-semibold tracking-wider text-[#8ea7c4] uppercase">
              Aircraft Details
            </div>
            <dl className="space-y-2 text-xs">
              <div className="flex items-center justify-between gap-3">
                <dt className="text-[#8ea7c4]">ICAO24 Hex</dt>
                <dd className="font-mono font-semibold text-[#eef4fb]">{plane.icao_hex || "Not broadcast"}</dd>
              </div>
              <div className="flex items-center justify-between gap-3">
                <dt className="text-[#8ea7c4]">Registration</dt>
                <dd className="font-mono font-semibold text-[#eef4fb]">{plane.registration || "—"}</dd>
              </div>
              <div className="flex items-center justify-between gap-3">
                <dt className="text-[#8ea7c4]">Operator</dt>
                <dd className="truncate font-medium text-[#eef4fb]">{plane.operator || "—"}</dd>
              </div>
              {plane.confidence ? (
                <div className="flex items-center justify-between gap-3">
                  <dt className="text-[#8ea7c4]">Confidence</dt>
                  <dd className="font-semibold text-[#eef4fb]">{plane.confidence}</dd>
                </div>
              ) : null}
              {plane.source_detail ? (
                <div className="flex items-start justify-between gap-3">
                  <dt className="shrink-0 text-[#8ea7c4]">Source</dt>
                  <dd className="text-right text-[#cbd5e1]">{plane.source_detail}</dd>
                </div>
              ) : null}
              {typeof plane.user_sighting_count === "number" && plane.user_sighting_count > 0 ? (
                <div className="flex items-center justify-between gap-3 border-t border-[#1d2e4a] pt-2">
                  <dt className="text-[#8ea7c4]">Your Sightings</dt>
                  <dd className="font-mono font-semibold text-[#38bdf8]">
                    {plane.user_sighting_count} pass{plane.user_sighting_count === 1 ? "" : "es"}
                  </dd>
                </div>
              ) : null}
            </dl>
          </section>

          {/* Rarity Breakdown */}
          {plane.rarity_reasons && plane.rarity_reasons.length > 0 ? (
            <section aria-label="Rarity factors" className="rounded-xl border border-[#1d2e4a] bg-[#0f1a2f] p-4">
              <div className="mb-2 text-[11px] font-semibold tracking-wider text-[#8ea7c4] uppercase">
                Why This Plane Stood Out
              </div>
              <div className="flex flex-wrap gap-1.5">
                {plane.rarity_reasons.map((reason) => (
                  <Badge key={reason} tone="brand">
                    {reason}
                  </Badge>
                ))}
              </div>
            </section>
          ) : null}
        </div>

        {/* Drawer Footer */}
        <div className="border-t border-[#1d2e4a] bg-[#0e182d] px-5 py-3">
          <Button variant="secondary" size="sm" className="w-full" onClick={onClose}>
            Done
          </Button>
        </div>
      </div>
    </div>
  );
}
