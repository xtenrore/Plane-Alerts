import React, { useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle,
  Compass03,
  MarkerPin01,
  Plus,
  Stars02,
  XClose,
} from "@untitledui/icons";
import { apiGet, apiPatch, apiPost } from "@/utils/api-client";
import { Badge, Button, Card } from "@/components/base/ui-primitives";

export interface AirlineAndConditionsProps {
  excludedAirlines: string[];
  excludedByType: Record<string, string[]>;
  poorConditionsMode: "suppress" | "alert_with_warning";
  onChangeExcludedAirlines: (next: string[]) => void;
  onChangeExcludedByType: (next: Record<string, string[]>) => void;
  onChangePoorConditionsMode: (next: "suppress" | "alert_with_warning") => void;
}

export function AirlineAndConditionsPanel({
  excludedAirlines,
  excludedByType,
  poorConditionsMode,
  onChangeExcludedAirlines,
  onChangeExcludedByType,
  onChangePoorConditionsMode,
}: AirlineAndConditionsProps) {
  const [planeCode, setPlaneCode] = useState("");
  const [airlineCode, setAirlineCode] = useState("");
  const [globalAirline, setGlobalAirline] = useState("");

  const addPair = () => {
    const t = planeCode.trim().toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 6);
    const a = airlineCode.trim().toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 5);
    if (!t || !a) return;
    const prev = excludedByType[t] || [];
    if (!prev.includes(a)) {
      onChangeExcludedByType({ ...excludedByType, [t]: [...prev, a] });
    }
    setPlaneCode("");
    setAirlineCode("");
  };

  const removePair = (t: string, a: string) => {
    const remaining = (excludedByType[t] || []).filter((x) => x !== a);
    const next = { ...excludedByType };
    if (remaining.length === 0) delete next[t];
    else next[t] = remaining;
    onChangeExcludedByType(next);
  };

  const addGlobalAirline = () => {
    const a = globalAirline.trim().toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 5);
    if (!a) return;
    if (!excludedAirlines.includes(a)) {
      onChangeExcludedAirlines([...excludedAirlines, a]);
    }
    setGlobalAirline("");
  };

  return (
    <div className="mt-5 space-y-5 border-t border-[#232736] pt-5">
      {/* Airline-on-Specific-Plane Exclusions */}
      <div className="grid gap-4 md:grid-cols-2">
        <div className="rounded-xl border border-[#232736] bg-[#0b0d13] p-4">
          <div className="text-xs font-semibold uppercase tracking-wider text-[#c7bfff]">
            Mute Specific Airline on Specific Plane
          </div>
          <p className="mt-1 text-xs text-[#9aa3b8]">
            Example: mute <code className="font-mono text-[#f4f4f8]">THY</code> on <code className="font-mono text-[#f4f4f8]">B738</code> while still receiving alerts for THY A350s or other airlines&apos; B738s.
          </p>
          <div className="mt-3 flex flex-wrap gap-2">
            <input
              value={airlineCode}
              onChange={(e) => setAirlineCode(e.target.value.toUpperCase())}
              placeholder="Airline ICAO (e.g. THY)"
              className="w-36 rounded-lg border border-[#272c3d] bg-[#09090b] px-2.5 py-1.5 font-mono text-xs text-[#f4f4f8]"
            />
            <input
              value={planeCode}
              onChange={(e) => setPlaneCode(e.target.value.toUpperCase())}
              placeholder="Plane (e.g. B738 or B737)"
              className="w-40 rounded-lg border border-[#272c3d] bg-[#09090b] px-2.5 py-1.5 font-mono text-xs text-[#f4f4f8]"
            />
            <Button size="sm" variant="secondary" onClick={addPair}>
              <Plus className="size-3.5" aria-hidden="true" />
              Add Rule
            </Button>
          </div>
          {Object.keys(excludedByType).length > 0 ? (
            <div className="mt-3 flex flex-wrap gap-1.5">
              {Object.entries(excludedByType).flatMap(([tcode, airlines]) =>
                airlines.map((acode) => (
                  <span
                    key={`${tcode}-${acode}`}
                    className="inline-flex items-center gap-1.5 rounded-full border border-rose-500/40 bg-rose-500/15 px-2.5 py-0.5 font-mono text-xs text-rose-200"
                  >
                    Mute {acode} on {tcode}
                    <button
                      type="button"
                      onClick={() => removePair(tcode, acode)}
                      aria-label={`Remove mute ${acode} on ${tcode}`}
                      className="hover:text-white cursor-pointer"
                    >
                      <XClose className="size-3" aria-hidden="true" />
                    </button>
                  </span>
                ))
              )}
            </div>
          ) : null}
        </div>

        {/* Poor Weather & Nighttime Visibility Behavior Button */}
        <div className="rounded-xl border border-[#232736] bg-[#0b0d13] p-4">
          <div className="text-xs font-semibold uppercase tracking-wider text-[#38bdf8]">
            Poor Conditions Behavior (Clouds &amp; Nighttime)
          </div>
          <p className="mt-1 text-xs text-[#9aa3b8]">
            Choose what happens when sky conditions are poor (heavy cloud cover, after sunset, or before sunrise at your coordinates).
          </p>
          <div className="mt-3 grid grid-cols-2 gap-2">
            <button
              type="button"
              data-pa-poor-mode="alert_with_warning"
              onClick={() => onChangePoorConditionsMode("alert_with_warning")}
              className={`rounded-lg border px-3 py-2.5 text-left text-xs transition cursor-pointer ${
                poorConditionsMode === "alert_with_warning"
                  ? "border-[#8b7cff] bg-[#7c6cff]/20 text-[#f4f4f8]"
                  : "border-[#272c3d] bg-[#11131a] text-[#9aa3b8] hover:text-[#f4f4f8]"
              }`}
            >
              <div className="font-semibold">Alert + Condition Warning</div>
              <div className="mt-0.5 text-[11px] opacity-80">Still send alert labeled &quot;Poor conditions&quot;</div>
            </button>
            <button
              type="button"
              data-pa-poor-mode="suppress"
              onClick={() => onChangePoorConditionsMode("suppress")}
              className={`rounded-lg border px-3 py-2.5 text-left text-xs transition cursor-pointer ${
                poorConditionsMode === "suppress"
                  ? "border-[#8b7cff] bg-[#7c6cff]/20 text-[#f4f4f8]"
                  : "border-[#272c3d] bg-[#11131a] text-[#9aa3b8] hover:text-[#f4f4f8]"
              }`}
            >
              <div className="font-semibold">Suppress Alerts</div>
              <div className="mt-0.5 text-[11px] opacity-80">Do not notify when cloudy or dark</div>
            </button>
          </div>

          <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-[#1e2230] pt-3">
            <input
              value={globalAirline}
              onChange={(e) => setGlobalAirline(e.target.value.toUpperCase())}
              placeholder="Mute airline globally (e.g. RYR)"
              className="w-48 rounded-lg border border-[#272c3d] bg-[#09090b] px-2.5 py-1 font-mono text-xs text-[#f4f4f8]"
            />
            <Button size="sm" variant="ghost" onClick={addGlobalAirline}>
              Mute Airline
            </Button>
            {excludedAirlines.map((a) => (
              <span
                key={a}
                className="inline-flex items-center gap-1 rounded-full border border-amber-500/35 bg-amber-500/15 px-2 py-0.5 font-mono text-[11px] text-amber-200"
              >
                {a}
                <button
                  type="button"
                  onClick={() => onChangeExcludedAirlines(excludedAirlines.filter((x) => x !== a))}
                  className="hover:text-white cursor-pointer"
                >
                  <XClose className="size-3" aria-hidden="true" />
                </button>
              </span>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}

export interface SmartLocationCardProps {
  activeProfile: {
    id: string;
    name: string;
    location_mode?: string;
    location_interval_minutes?: number;
  } | null;
  onRefresh: () => Promise<void>;
  onNotify: (tone: "success" | "error", text: string) => void;
}

export function SmartLocationCard({ activeProfile, onRefresh, onNotify }: SmartLocationCardProps) {
  const [mode, setMode] = useState<"fixed" | "live" | "smart_15km">(
    (activeProfile?.location_mode as "fixed" | "live" | "smart_15km") || "fixed"
  );
  const [intervalMin, setIntervalMin] = useState<number>(activeProfile?.location_interval_minutes || 5);
  const [saving, setSaving] = useState(false);
  const [statusNote, setStatusNote] = useState("");

  useEffect(() => {
    if (activeProfile?.location_mode) {
      setMode(activeProfile.location_mode as "fixed" | "live" | "smart_15km");
    }
    if (activeProfile?.location_interval_minutes) {
      setIntervalMin(activeProfile.location_interval_minutes);
    }
  }, [activeProfile?.id, activeProfile?.location_mode, activeProfile?.location_interval_minutes]);

  // Foreground Live / Smart r=15km location loop while app is open
  useEffect(() => {
    if (!activeProfile || mode === "fixed") return;

    const pullGpsAndPing = () => {
      if (!navigator.geolocation) return;
      navigator.geolocation.getCurrentPosition(
        async (pos) => {
          try {
            const res = await apiPost<{ updated_profile_coords: boolean; moved_km: number }>("/api/v7/me/location/ping", {
              profile_id: activeProfile.id,
              latitude: Number(pos.coords.latitude.toFixed(5)),
              longitude: Number(pos.coords.longitude.toFixed(5)),
              accuracy_m: pos.coords.accuracy,
            });
            setStatusNote(
              res.updated_profile_coords
                ? `GPS updated (moved ${res.moved_km} km)`
                : `GPS checked at ${new Date().toLocaleTimeString()}`
            );
            if (res.updated_profile_coords) void onRefresh();
          } catch {
            // silent retry next interval
          }
        },
        () => {},
        { enableHighAccuracy: true, timeout: 10000, maximumAge: 30000 }
      );
    };

    const tick = async () => {
      if (mode === "live") {
        pullGpsAndPing();
      } else if (mode === "smart_15km") {
        try {
          const check = await apiGet<{ should_pull_gps: boolean; threat_count: number }>(
            `/api/v7/me/location/smart-check?profile_id=${encodeURIComponent(activeProfile.id)}`
          );
          if (check.should_pull_gps) {
            setStatusNote(`${check.threat_count} matching plane(s) entering r=15 km zone — refreshing GPS...`);
            pullGpsAndPing();
          } else {
            setStatusNote(`Smart r=15 km watch quiet at ${new Date().toLocaleTimeString()}`);
          }
        } catch {
          // ignore transient errors
        }
      }
    };

    void tick();
    const ms = mode === "smart_15km" ? 60_000 : Math.max(1, intervalMin) * 60_000;
    const id = window.setInterval(() => void tick(), ms);
    return () => window.clearInterval(id);
  }, [activeProfile?.id, mode, intervalMin, onRefresh]);

  const handleSave = async (nextMode: "fixed" | "live" | "smart_15km", nextInterval = intervalMin) => {
    if (!activeProfile) return;
    setSaving(true);
    try {
      await apiPatch("/api/v7/me/location/mode", {
        profile_id: activeProfile.id,
        location_mode: nextMode,
        location_interval_minutes: nextInterval,
      });
      setMode(nextMode);
      setIntervalMin(nextInterval);
      onNotify("success", `Location mode set to ${nextMode === "smart_15km" ? "Smart (r = 15 km)" : nextMode === "live" ? `Live (every ${nextInterval}m)` : "Fixed"}.`);
      await onRefresh();
    } catch (err) {
      onNotify("error", err instanceof Error ? err.message : "Could not update location mode.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card className="border-[#272c3d]">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <Compass03 className="size-4 text-[#8b7cff]" aria-hidden="true" />
            <h3 className="font-display text-base font-bold text-[#f4f4f8]">
              Live &amp; Smart Location Tracking
            </h3>
            <Badge tone={mode === "smart_15km" ? "brand" : mode === "live" ? "success" : "neutral"}>
              {mode === "smart_15km" ? "Smart r=15 km" : mode === "live" ? `Live (${intervalMin}m)` : "Fixed"}
            </Badge>
          </div>
          <p className="mt-1 text-xs text-[#9aa3b8]">
            Update alerts as you travel: choose periodic Live GPS checks (default 5 min) or Smart mode, which watches a 15 km radius circle around you and only pulls GPS when a profile-matching plane is heading toward that zone.
          </p>
        </div>
      </div>

      <div className="mt-3 flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
        <AlertTriangle className="mt-0.5 size-4 shrink-0 text-amber-400" aria-hidden="true" />
        <span>
          <strong>Background note:</strong> Live and Smart location updates won&apos;t work while the app is not running in the background — keep Plane Alerts running for the best experience.
        </span>
      </div>

      <div className="mt-4 grid gap-2.5 sm:grid-cols-3">
        {(
          [
            { id: "fixed", title: "Fixed Location", desc: "Use the static coordinates saved on your profile." },
            { id: "live", title: "Live Location", desc: "Auto-check GPS on a fixed interval (default 5 min)." },
            { id: "smart_15km", title: "Smart (r = 15 km)", desc: "Watch a 15 km radius circle; pull GPS only when a matching plane heads in." },
          ] as const
        ).map((opt) => (
          <button
            key={opt.id}
            type="button"
            disabled={saving || !activeProfile}
            onClick={() => void handleSave(opt.id)}
            className={`rounded-xl border p-3 text-left transition cursor-pointer disabled:opacity-50 ${
              mode === opt.id
                ? "border-[#8b7cff] bg-[#7c6cff]/15 text-[#f4f4f8]"
                : "border-[#232736] bg-[#0b0d13] text-[#9aa3b8] hover:border-[#3b425c] hover:text-[#f4f4f8]"
            }`}
          >
            <div className="text-xs font-semibold">{opt.title}</div>
            <div className="mt-1 text-[11px] opacity-80">{opt.desc}</div>
          </button>
        ))}
      </div>

      {mode === "live" ? (
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <label className="text-xs text-[#9aa3b8]">Auto-check interval (minutes):</label>
          <input
            type="number"
            min={1}
            max={60}
            value={intervalMin}
            onChange={(e) => setIntervalMin(Math.max(1, Math.min(60, Number(e.target.value) || 5)))}
            className="w-20 rounded-lg border border-[#272c3d] bg-[#09090b] px-2.5 py-1 font-mono text-xs text-[#f4f4f8]"
          />
          <Button size="sm" variant="secondary" disabled={saving} onClick={() => void handleSave("live", intervalMin)}>
            Save Interval
          </Button>
        </div>
      ) : null}

      {statusNote ? (
        <div className="mt-2.5 flex items-center gap-1.5 font-mono text-[11px] text-[#8b7cff]">
          <MarkerPin01 className="size-3.5" aria-hidden="true" />
          {statusNote}
        </div>
      ) : null}
    </Card>
  );
}

export interface AiProfileBuilderBarProps {
  onApplied: () => Promise<void>;
  onNotify: (tone: "success" | "error", text: string) => void;
}

export function AiProfileBuilderBar({ onApplied, onNotify }: AiProfileBuilderBarProps) {
  const [prompt, setPrompt] = useState("");
  const [profileName, setProfileName] = useState("");
  const [loading, setLoading] = useState(false);
  const [applying, setApplying] = useState(false);
  const [result, setResult] = useState<{
    status: "ready" | "needs_clarification" | "unsupported";
    message: string;
    question?: string;
    draft?: Record<string, unknown> | null;
    engine?: string;
  } | null>(null);

  const handleDraft = async (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    if (!prompt.trim()) return;
    setLoading(true);
    try {
      const res = await apiPost<NonNullable<typeof result>>("/api/v7/me/profiles/ai-draft", {
        prompt: prompt.trim(),
        profile_name: profileName.trim() || null,
      });
      setResult(res);
    } catch (err) {
      onNotify("error", err instanceof Error ? err.message : "AI profile builder failed.");
    } finally {
      setLoading(false);
    }
  };

  const handleApply = async () => {
    if (!result?.draft) return;
    const draftCopy = { ...result.draft };
    if (profileName.trim()) {
      draftCopy.name = profileName.trim();
    }
    if (!draftCopy.name) {
      onNotify("error", "Please enter a name for this profile first.");
      return;
    }
    setApplying(true);
    try {
      await apiPost("/api/v7/me/profiles/ai-apply", {
        draft: draftCopy,
        activate: true,
      });
      onNotify("success", `Custom AI profile "${String(draftCopy.name)}" saved & activated!`);
      setPrompt("");
      setProfileName("");
      setResult(null);
      await onApplied();
    } catch (err) {
      onNotify("error", err instanceof Error ? err.message : "Could not save AI profile.");
    } finally {
      setApplying(false);
    }
  };

  const customSummary = ((result?.draft?.rules as Record<string, unknown> | undefined)?.custom_summary as string[] | undefined) || [];

  return (
    <Card data-pa-ai-profile-bar="true" className="border-[#7c6cff]/40 bg-gradient-to-b from-[#141524] to-[#11131a]">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Stars02 className="size-4 text-[#c7bfff]" aria-hidden="true" />
          <h3 className="font-display text-base font-bold text-[#f4f4f8]">
            Describe Your Profile with AI
          </h3>
          <Badge tone="brand">Custom Rules Engine</Badge>
        </div>
        <span className="font-mono text-[11px] text-[#9aa3b8]">No limits on supported ADS-B &amp; airframe rules</span>
      </div>
      <p className="mt-1 text-xs text-[#9aa3b8]">
        Type any rule in plain English — e.g. <em>&quot;Don&apos;t alert me of B737s if they&apos;re younger than 5y&quot;</em> or <em>&quot;Only widebodies &amp; military below 20000 ft, mute Turkish Airlines B738s&quot;</em>. Rules beyond standard checkboxes appear as Custom Profiles.
      </p>

      <form onSubmit={handleDraft} className="mt-3 flex flex-wrap gap-2">
        <input
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder="Describe the exact planes or rules you want..."
          className="min-w-[240px] flex-1 rounded-xl border border-[#2d3247] bg-[#09090b] px-3.5 py-2.5 text-sm text-[#f4f4f8] placeholder:text-[#667085] focus:border-[#8b7cff] focus:outline-none"
        />
        <Button type="submit" disabled={loading || !prompt.trim()}>
          <Stars02 className="size-4" aria-hidden="true" />
          {loading ? "Building..." : "Build with AI"}
        </Button>
      </form>

      {result ? (
        <div className="mt-4 rounded-xl border border-[#272c3d] bg-[#0b0d13] p-4 space-y-3">
          {result.status === "unsupported" ? (
            <div className="flex items-start gap-2.5 text-sm text-amber-200">
              <AlertTriangle className="mt-0.5 size-4 shrink-0 text-amber-400" aria-hidden="true" />
              <span>{result.message}</span>
            </div>
          ) : (
            <>
              <div className="text-sm text-[#f4f4f8]">{result.question || result.message}</div>
              {customSummary.length > 0 ? (
                <div className="flex flex-wrap gap-1.5">
                  {customSummary.map((rule) => (
                    <Badge key={rule} tone="brand">{rule}</Badge>
                  ))}
                </div>
              ) : null}
              <div className="flex flex-wrap items-center gap-2 pt-1">
                <input
                  value={profileName || String(result.draft?.name || "")}
                  onChange={(e) => setProfileName(e.target.value)}
                  placeholder="Profile name (e.g. Classic Jets)"
                  className="w-56 rounded-lg border border-[#272c3d] bg-[#09090b] px-3 py-1.5 text-xs text-[#f4f4f8]"
                />
                <Button size="sm" disabled={applying} onClick={() => void handleApply()}>
                  <CheckCircle className="size-3.5" aria-hidden="true" />
                  {applying ? "Saving..." : "Save & Activate Custom Profile"}
                </Button>
                <Button size="sm" variant="ghost" onClick={() => setResult(null)}>
                  Dismiss
                </Button>
              </div>
            </>
          )}
        </div>
      ) : null}
    </Card>
  );
}
