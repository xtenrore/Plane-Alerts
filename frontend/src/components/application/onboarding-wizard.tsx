import React, { useEffect, useMemo, useState } from "react";
import {
  ArrowRight,
  BellRinging01,
  CheckCircle,
  Compass03,
  HelpCircle,
  MarkerPin01,
  Plane,
  Settings01,
  Stars02,
} from "@untitledui/icons";
import { apiPatch, apiPost } from "@/utils/api-client";
import { Badge, Button, NativeDialog } from "@/components/base/ui-primitives";
import { LocationMapPicker } from "@/components/application/location-map-picker";

type DeviceKind = "ios_safari" | "android_chrome" | "desktop_chrome" | "macos_safari";
type WizardStep = "intro" | "pwa" | "location_perm" | "location_pick" | "profiles" | "extras";

const WELCOME_WORDS = [
  "Welcome",
  "to",
  "the",
  "most",
  "advanced",
  "plane",
  "notification",
  "system,",
  "Plane",
  "Alerts.",
  "Let's",
  "get",
  "you",
  "set",
  "up...",
];

const DEVICE_GUIDES: Record<DeviceKind, { label: string; steps: string[] }> = {
  ios_safari: {
    label: "iPhone / iPad (Safari)",
    steps: [
      "Tap the Share button (square with upward arrow) at the bottom of Safari.",
      "Scroll down and tap 'Add to Home Screen'.",
      "Tap 'Add' in the top-right corner, then open Plane Alerts from your Home Screen.",
    ],
  },
  android_chrome: {
    label: "Android (Chrome)",
    steps: [
      "Tap the three-dot menu (⋮) in the top-right corner of Chrome.",
      "Tap 'Add to Home screen' or 'Install app'.",
      "Confirm 'Install', then launch Plane Alerts from your Home Screen.",
    ],
  },
  desktop_chrome: {
    label: "Desktop (Chrome / Edge / Brave)",
    steps: [
      "Click the Install icon inside the right side of your browser address bar.",
      "Or open the browser menu → 'Cast, save, and share' → 'Install Plane Alerts'.",
      "Pin it to your dock or taskbar for instant flight alerts.",
    ],
  },
  macos_safari: {
    label: "Mac (Safari)",
    steps: [
      "Click 'File' in the macOS menu bar (or the Share icon in Safari).",
      "Choose 'Add to Dock...'.",
      "Click 'Add' to launch Plane Alerts as a standalone desktop app.",
    ],
  },
};

function detectDevice(): DeviceKind {
  const ua = typeof navigator !== "undefined" ? navigator.userAgent || "" : "";
  if (/iPhone|iPad|iPod/i.test(ua)) return "ios_safari";
  if (/Android/i.test(ua)) return "android_chrome";
  if (/Macintosh/i.test(ua) && /Safari/i.test(ua) && !/Chrome|Chromium|Edg/i.test(ua)) return "macos_safari";
  return "desktop_chrome";
}

const PROFILE_PRESETS = [
  {
    id: "all",
    title: "All Overhead Aircraft",
    desc: "Track every qualifying plane crossing your horizon.",
    categories: ["All Aircraft"],
  },
  {
    id: "rare_military",
    title: "Military, Government & Rare",
    desc: "Fighters, tankers, AWACS, state jets & experimental flights.",
    categories: ["Military", "Government", "Experimental"],
  },
  {
    id: "heavies_cargo",
    title: "Widebodies & Heavy Cargo",
    desc: "A380, 747, 777, A350, An-124, Beluga & heavy freighters.",
    categories: ["Large Airliners", "Cargo"],
  },
  {
    id: "biz_heli",
    title: "Business Jets & Helicopters",
    desc: "Gulfstreams, Globals, VIP airliners & rotorcraft.",
    categories: ["Business Jets", "Helicopters", "VIP Aircraft"],
  },
];

export interface OnboardingWizardProps {
  initialState?: Record<string, unknown>;
  onComplete: (openAdvanced?: boolean) => Promise<void> | void;
  onNotify: (tone: "success" | "error", text: string) => void;
}

export function OnboardingWizard({ initialState, onComplete, onNotify }: OnboardingWizardProps) {
  const savedStep = (initialState?.step as WizardStep | undefined) || "intro";
  const [step, setStep] = useState<WizardStep>(savedStep);
  const [highlightedWordIdx, setHighlightedWordIdx] = useState<number>(savedStep === "intro" ? 0 : WELCOME_WORDS.length);
  const [pwaButtonsVisible, setPwaButtonsVisible] = useState(savedStep !== "intro");
  const [showPwaGuide, setShowPwaGuide] = useState(false);
  const [device, setDevice] = useState<DeviceKind>(() => detectDevice());
  const [showDevicePicker, setShowDevicePicker] = useState(false);

  // Location state
  const [gpsStatus, setGpsStatus] = useState<"idle" | "requesting" | "granted" | "denied">("idle");
  const [gpsCoords, setGpsCoords] = useState<{ lat: number; lon: number } | null>(() => {
    const lat = Number(initialState?.gps_lat);
    const lon = Number(initialState?.gps_lon);
    return Number.isFinite(lat) && Number.isFinite(lon) && (lat !== 0 || lon !== 0) ? { lat, lon } : null;
  });
  const [locationMode, setLocationMode] = useState<"choose" | "current_map" | "specific_map">("choose");
  const [selectedCoords, setSelectedCoords] = useState<{ lat: number; lon: number } | null>(() => {
    const lat = Number(initialState?.selected_lat);
    const lon = Number(initialState?.selected_lon);
    return Number.isFinite(lat) && Number.isFinite(lon) && (lat !== 0 || lon !== 0) ? { lat, lon } : null;
  });

  // Profile & simple extras
  const [presetId, setPresetId] = useState<string>(String(initialState?.profile_preset || "all"));
  const [profileName, setProfileName] = useState<string>(String(initialState?.profile_name || "My Horizon"));
  const [radiusKm, setRadiusKm] = useState<number>(Number(initialState?.radius_km || 15));
  const [dailySummaryEnabled, setDailySummaryEnabled] = useState<boolean>(
    initialState?.daily_summary_enabled !== undefined ? Boolean(initialState.daily_summary_enabled) : true
  );
  const [suppressPoorWeather, setSuppressPoorWeather] = useState<boolean>(false);
  const [saving, setSaving] = useState(false);

  // Request a Setting modal
  const [requestOpen, setRequestOpen] = useState(false);
  const [reqTitle, setReqTitle] = useState("");
  const [reqDesc, setReqDesc] = useState("");
  const [sendingReq, setSendingReq] = useState(false);

  const persistProgress = async (patch: Record<string, unknown>) => {
    try {
      await apiPatch("/api/v7/me/onboarding", patch);
    } catch {
      // keep UI responsive even on transient network hiccups
    }
  };

  // Step 1 word-by-word highlight animation -> smoothly advances to Step 2
  useEffect(() => {
    if (step !== "intro") return;
    if (highlightedWordIdx < WELCOME_WORDS.length) {
      const timer = window.setTimeout(() => setHighlightedWordIdx((i) => i + 1), 175);
      return () => window.clearTimeout(timer);
    }
    const nextTimer = window.setTimeout(() => {
      setStep("pwa");
      void persistProgress({ step: "pwa" });
    }, 900);
    return () => window.clearTimeout(nextTimer);
  }, [step, highlightedWordIdx]);

  // Step 2 button fade-in
  useEffect(() => {
    if (step !== "pwa") return;
    setPwaButtonsVisible(false);
    const t = window.setTimeout(() => setPwaButtonsVisible(true), 450);
    return () => window.clearTimeout(t);
  }, [step]);

  const handleRequestLocationPermission = () => {
    if (!navigator.geolocation) {
      setGpsStatus("denied");
      onNotify("error", "Browser geolocation unavailable — you can pick your location on the map.");
      setStep("location_pick");
      setLocationMode("specific_map");
      void persistProgress({ step: "location_pick" });
      return;
    }
    setGpsStatus("requesting");
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const coords = {
          lat: Number(pos.coords.latitude.toFixed(5)),
          lon: Number(pos.coords.longitude.toFixed(5)),
        };
        setGpsCoords(coords);
        setGpsStatus("granted");
        setStep("location_pick");
        setLocationMode("choose");
        void persistProgress({
          step: "location_pick",
          extra: { gps_lat: coords.lat, gps_lon: coords.lon },
        });
      },
      () => {
        setGpsStatus("denied");
        onNotify("error", "Location permission denied or unavailable. Select your location directly on the map.");
        setStep("location_pick");
        setLocationMode("specific_map");
        void persistProgress({ step: "location_pick" });
      },
      { enableHighAccuracy: true, timeout: 12000, maximumAge: 60000 }
    );
  };

  const confirmLocationAndNext = async () => {
    if (!selectedCoords) {
      onNotify("error", "Click a point on the map first to set your spotting location.");
      return;
    }
    await persistProgress({
      step: "profiles",
      location_choice: locationMode === "current_map" ? "current" : "specific",
      extra: {
        selected_lat: selectedCoords.lat,
        selected_lon: selectedCoords.lon,
        radius_km: radiusKm,
      },
    });
    setStep("profiles");
  };

  const finishOnboarding = async (openAdvanced = false) => {
    setSaving(true);
    try {
      const preset = PROFILE_PRESETS.find((p) => p.id === presetId) || PROFILE_PRESETS[0];
      const lat = selectedCoords?.lat ?? gpsCoords?.lat ?? 0;
      const lon = selectedCoords?.lon ?? gpsCoords?.lon ?? 0;

      await apiPost("/api/v7/me/profiles", {
        name: profileName.trim() || "My Horizon",
        latitude: lat,
        longitude: lon,
        radius_km: radiusKm,
        filter: { selected_categories: preset.categories, custom_aircraft: [], disabled_types: [] },
        rules: { poor_conditions_mode: suppressPoorWeather ? "suppress" : "alert_with_warning" },
        notifications_enabled: true,
        activate: true,
      });

      if (dailySummaryEnabled) {
        const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
        await apiPatch("/api/v7/me/daily-summary", {
          enabled: true,
          timezone: tz,
        }).catch(() => {});
      }

      await apiPatch("/api/v7/me/onboarding", {
        step: "completed",
        pwa_acknowledged: true,
        profile_preset: presetId,
        daily_summary_enabled: dailySummaryEnabled,
        completed: true,
      });

      onNotify("success", "Setup complete! Plane Alerts is ready.");
      await onComplete(openAdvanced);
    } catch (err) {
      onNotify("error", err instanceof Error ? err.message : "Could not save onboarding setup.");
    } finally {
      setSaving(false);
    }
  };

  const handleSubmitSettingRequest = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!reqTitle.trim()) return;
    setSendingReq(true);
    try {
      await apiPost("/api/v7/me/setting-requests", {
        title: reqTitle.trim(),
        description: reqDesc.trim(),
        context: { source: "onboarding_wizard", step },
      });
      setReqTitle("");
      setReqDesc("");
      setRequestOpen(false);
      onNotify("success", "Setting request sent to Prediction Lab! Our team will review it.");
    } catch (err) {
      onNotify("error", err instanceof Error ? err.message : "Could not submit setting request.");
    } finally {
      setSendingReq(false);
    }
  };

  const currentGuide = useMemo(() => DEVICE_GUIDES[device], [device]);

  return (
    <div
      data-pa-onboarding-wizard="true"
      className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-[#09090b]/96 px-4 py-8 backdrop-blur-xl"
    >
      <div className="w-full max-w-2xl rounded-2xl border border-[#272c3d] bg-[#11131a] p-6 shadow-2xl sm:p-9">
        {/* Header brand pill */}
        <div className="mb-6 flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <span className="flex size-8 items-center justify-center rounded-lg border border-[#7c6cff]/40 bg-[#7c6cff]/15">
              <Plane className="size-4 text-[#c7bfff]" aria-hidden="true" />
            </span>
            <span className="font-mono text-xs font-semibold uppercase tracking-widest text-[#c7bfff]">
              Plane Alerts Setup
            </span>
          </div>
          {step !== "intro" ? (
            <Badge tone="neutral">
              {step === "pwa"
                ? "Step 1 of 4 · Home Screen"
                : step === "location_perm" || step === "location_pick"
                  ? "Step 2 of 4 · Location"
                  : step === "profiles"
                    ? "Step 3 of 4 · Aircraft"
                    : "Step 4 of 4 · Finish"}
            </Badge>
          ) : null}
        </div>

        {/* STEP 1: Word-by-word animated welcome */}
        {step === "intro" ? (
          <div className="py-10 text-center">
            <p className="font-display text-2xl font-bold leading-snug tracking-tight sm:text-4xl">
              {WELCOME_WORDS.map((word, idx) => {
                const lit = idx < highlightedWordIdx;
                return (
                  <span
                    key={`${word}-${idx}`}
                    className={`mr-2 inline-block transition-all duration-300 ${
                      lit
                        ? "text-[#f4f4f8] drop-shadow-[0_0_16px_rgba(124,108,255,0.55)]"
                        : "text-[#353a4f]"
                    }`}
                  >
                    {word}
                  </span>
                );
              })}
            </p>
            <div className="mt-8">
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  setStep("pwa");
                  void persistProgress({ step: "pwa" });
                }}
              >
                Continue now
                <ArrowRight className="size-4" aria-hidden="true" />
              </Button>
            </div>
          </div>
        ) : null}

        {/* STEP 2: Add to Home Screen */}
        {step === "pwa" ? (
          <div className="pa-fade-up space-y-6">
            <div>
              <h2 className="font-display text-2xl font-bold text-[#f4f4f8]">
                Please add this app to your home screen for the best experience.
              </h2>
              <p className="mt-2 text-sm text-[#9aa3b8]">
                Installing Plane Alerts to your home screen unlocks native iOS &amp; Android lock-screen flight push notifications and instant launch.
              </p>
            </div>

            {showPwaGuide ? (
              <div className="rounded-xl border border-[#2b3146] bg-[#0b0d13] p-4 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Badge tone="brand">Detected: {currentGuide.label}</Badge>
                  </div>
                  <button
                    type="button"
                    onClick={() => setShowDevicePicker((v) => !v)}
                    className="text-xs font-medium text-[#8b7cff] hover:text-[#c7bfff] underline cursor-pointer"
                  >
                    Not your device?
                  </button>
                </div>

                {showDevicePicker ? (
                  <div className="flex flex-wrap gap-1.5 pt-1">
                    {(Object.keys(DEVICE_GUIDES) as DeviceKind[]).map((k) => (
                      <button
                        key={k}
                        type="button"
                        onClick={() => {
                          setDevice(k);
                          setShowDevicePicker(false);
                        }}
                        className={`rounded-lg border px-2.5 py-1 text-xs cursor-pointer ${
                          device === k
                            ? "border-[#7c6cff] bg-[#7c6cff]/20 text-[#f4f4f8]"
                            : "border-[#272c3d] bg-[#141722] text-[#9aa3b8] hover:text-[#f4f4f8]"
                        }`}
                      >
                        {DEVICE_GUIDES[k].label}
                      </button>
                    ))}
                  </div>
                ) : null}

                <ol className="list-decimal space-y-2 pl-5 text-sm text-[#d4d8e6]">
                  {currentGuide.steps.map((s) => (
                    <li key={s}>{s}</li>
                  ))}
                </ol>
              </div>
            ) : null}

            <div
              className={`flex flex-wrap items-center gap-3 transition-opacity duration-500 ${
                pwaButtonsVisible ? "opacity-100" : "opacity-0"
              }`}
            >
              <Button variant="secondary" onClick={() => setShowPwaGuide((v) => !v)}>
                <HelpCircle className="size-4 text-[#8b7cff]" aria-hidden="true" />
                How do I do this?
              </Button>
              <Button
                onClick={() => {
                  setStep("location_perm");
                  void persistProgress({ step: "location_perm", pwa_acknowledged: true });
                }}
              >
                Added, continue
                <ArrowRight className="size-4" aria-hidden="true" />
              </Button>
            </div>
          </div>
        ) : null}

        {/* STEP 3A: Single-button Location Permission */}
        {step === "location_perm" ? (
          <div className="pa-fade-up space-y-6 py-4 text-center">
            <div className="mx-auto flex size-14 items-center justify-center rounded-2xl border border-[#7c6cff]/40 bg-[#7c6cff]/15">
              <Compass03 className="size-7 text-[#c7bfff]" aria-hidden="true" />
            </div>
            <div>
              <h2 className="font-display text-2xl font-bold text-[#f4f4f8]">
                Enable location access so we know which sky to watch
              </h2>
              <p className="mx-auto mt-2 max-w-md text-sm text-[#9aa3b8]">
                Please allow location access so Plane Alerts can determine where you want overhead alerts. You can still pick a different spot on the map afterward.
              </p>
            </div>
            <div className="flex justify-center">
              <button
                type="button"
                disabled={gpsStatus === "requesting"}
                onClick={handleRequestLocationPermission}
                className="inline-flex h-12 items-center justify-center gap-2 rounded-xl bg-gradient-to-r from-[#7c6cff] to-[#38bdf8] px-6 text-sm font-semibold text-[#09090b] shadow-lg transition hover:brightness-110 disabled:opacity-50 cursor-pointer"
              >
                <MarkerPin01 className="size-4" aria-hidden="true" />
                {gpsStatus === "requesting" ? "Requesting Location..." : "Enable Location Services"}
              </button>
            </div>
          </div>
        ) : null}

        {/* STEP 3B: Choose Current Location vs Specific Location + Interactive Leaflet Dark Map */}
        {step === "location_pick" ? (
          <div className="pa-fade-up space-y-5">
            {locationMode === "choose" ? (
              <>
                <div>
                  <h2 className="font-display text-2xl font-bold text-[#f4f4f8]">
                    Choose your spotting location
                  </h2>
                  <p className="mt-1 text-sm text-[#9aa3b8]">
                    Track planes overhead where you are right now, or pin a specific airport, backyard, or balcony.
                  </p>
                </div>
                <div className="grid gap-3 sm:grid-cols-2">
                  <button
                    type="button"
                    onClick={() => {
                      if (gpsCoords) setSelectedCoords(gpsCoords);
                      setLocationMode("current_map");
                    }}
                    className="rounded-xl border border-[#7c6cff]/50 bg-[#171928] p-4 text-left transition hover:border-[#8b7cff] cursor-pointer"
                  >
                    <div className="font-semibold text-[#f4f4f8]">Use your current location</div>
                    <p className="mt-1 text-xs text-[#9aa3b8]">
                      Preview your live GPS pin on the map and confirm with one tap.
                    </p>
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setSelectedCoords(null);
                      setLocationMode("specific_map");
                    }}
                    className="rounded-xl border border-[#272c3d] bg-[#141722] p-4 text-left transition hover:border-[#38bdf8] cursor-pointer"
                  >
                    <div className="font-semibold text-[#f4f4f8]">Use a specific location</div>
                    <p className="mt-1 text-xs text-[#9aa3b8]">
                      See your current GPS as a reference and click anywhere on the map to set your spot.
                    </p>
                  </button>
                </div>
              </>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <h2 className="font-display text-xl font-bold text-[#f4f4f8]">
                      {locationMode === "current_map" ? "Confirm your current location" : "Click on the map to choose a location"}
                    </h2>
                    <p className="mt-0.5 text-xs text-[#9aa3b8]">
                      {locationMode === "current_map"
                        ? "You can tap anywhere on the map to fine-tune, or click 'Yes, set' to continue."
                        : "Your current GPS is shown as a dashed blue reference dot. Click anywhere to place your pin."}
                    </p>
                  </div>
                  {selectedCoords ? (
                    <Badge tone="brand">
                      {selectedCoords.lat.toFixed(4)}, {selectedCoords.lon.toFixed(4)}
                    </Badge>
                  ) : (
                    <Badge tone="warning">No pin selected yet</Badge>
                  )}
                </div>

                <LocationMapPicker
                  selected={selectedCoords}
                  referenceLocation={gpsCoords}
                  radiusKm={radiusKm}
                  onSelect={(coords) => setSelectedCoords(coords)}
                />

                <div>
                  <label className="text-xs text-[#9aa3b8]">Alert Radius: {radiusKm} km</label>
                  <input
                    type="range"
                    min={2}
                    max={100}
                    value={radiusKm}
                    onChange={(e) => setRadiusKm(Number(e.target.value))}
                    className="mt-1.5 w-full accent-[#8b7cff] cursor-pointer"
                  />
                </div>

                <div className="flex flex-wrap items-center justify-between gap-3">
                  {locationMode === "current_map" ? (
                    <Button
                      variant="secondary"
                      onClick={() => {
                        setSelectedCoords(null);
                        setLocationMode("specific_map");
                      }}
                    >
                      Select a different location
                    </Button>
                  ) : (
                    <Button
                      variant="ghost"
                      onClick={() => setLocationMode("choose")}
                    >
                      Back
                    </Button>
                  )}
                  <Button disabled={!selectedCoords} onClick={() => void confirmLocationAndNext()}>
                    <CheckCircle className="size-4" aria-hidden="true" />
                    Yes, set
                  </Button>
                </div>
              </>
            )}
          </div>
        ) : null}

        {/* STEP 4: Guided Profile Picker */}
        {step === "profiles" ? (
          <div className="pa-fade-up space-y-5">
            <div>
              <h2 className="font-display text-2xl font-bold text-[#f4f4f8]">
                Which aircraft should alert you?
              </h2>
              <p className="mt-1 text-sm text-[#9aa3b8]">
                Pick a starting profile — you can customize individual types, airline exclusions, or describe rules with AI anytime later.
              </p>
            </div>

            <div>
              <label className="text-xs text-[#9aa3b8]">Profile Name</label>
              <input
                value={profileName}
                onChange={(e) => setProfileName(e.target.value)}
                className="mt-1 w-full rounded-lg border border-[#272c3d] bg-[#09090b] px-3 py-2 text-sm text-[#f4f4f8]"
              />
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              {PROFILE_PRESETS.map((preset) => {
                const active = presetId === preset.id;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    onClick={() => setPresetId(preset.id)}
                    className={`rounded-xl border p-3.5 text-left transition cursor-pointer ${
                      active
                        ? "border-[#8b7cff] bg-[#7c6cff]/15"
                        : "border-[#272c3d] bg-[#0e1017] hover:border-[#3b425c]"
                    }`}
                  >
                    <div className="font-semibold text-[#f4f4f8]">{preset.title}</div>
                    <p className="mt-1 text-xs text-[#9aa3b8]">{preset.desc}</p>
                  </button>
                );
              })}
            </div>

            <div className="flex justify-between gap-3">
              <Button variant="ghost" onClick={() => setStep("location_pick")}>
                Back
              </Button>
              <Button
                onClick={() => {
                  setStep("extras");
                  void persistProgress({ step: "extras", profile_preset: presetId, extra: { profile_name: profileName } });
                }}
              >
                Continue
                <ArrowRight className="size-4" aria-hidden="true" />
              </Button>
            </div>
          </div>
        ) : null}

        {/* STEP 5: Simple Extras + Open Advanced Settings + Request a Setting */}
        {step === "extras" ? (
          <div className="pa-fade-up space-y-5">
            <div>
              <h2 className="font-display text-2xl font-bold text-[#f4f4f8]">
                Quick preferences
              </h2>
              <p className="mt-1 text-sm text-[#9aa3b8]">
                Just the essentials to get started — advanced filters, custom AI rules, and Smart 15 km location are one click away.
              </p>
            </div>

            <div className="space-y-3">
              <label className="flex items-start gap-3 rounded-xl border border-[#272c3d] bg-[#0e1017] p-3.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={dailySummaryEnabled}
                  onChange={(e) => setDailySummaryEnabled(e.target.checked)}
                  className="mt-0.5 size-4 accent-[#8b7cff]"
                />
                <div>
                  <div className="text-sm font-medium text-[#f4f4f8]">Enable Daily Rare Spotting Summary</div>
                  <div className="text-xs text-[#9aa3b8]">Receive an AI-written morning recap of the rarest planes that crossed your sky.</div>
                </div>
              </label>

              <label className="flex items-start gap-3 rounded-xl border border-[#272c3d] bg-[#0e1017] p-3.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={suppressPoorWeather}
                  onChange={(e) => setSuppressPoorWeather(e.target.checked)}
                  className="mt-0.5 size-4 accent-[#8b7cff]"
                />
                <div>
                  <div className="text-sm font-medium text-[#f4f4f8]">Mute alerts in heavy clouds or after sunset</div>
                  <div className="text-xs text-[#9aa3b8]">Leave unchecked to still receive alerts tagged with a poor-visibility warning.</div>
                </div>
              </label>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[#232736] pt-4">
              <div className="flex flex-wrap gap-2">
                <Button variant="secondary" size="sm" disabled={saving} onClick={() => void finishOnboarding(true)}>
                  <Settings01 className="size-3.5" aria-hidden="true" />
                  Open Advanced Settings
                </Button>
                <Button variant="ghost" size="sm" onClick={() => setRequestOpen(true)}>
                  <Stars02 className="size-3.5 text-[#8b7cff]" aria-hidden="true" />
                  Request a Setting
                </Button>
              </div>
              <Button disabled={saving} onClick={() => void finishOnboarding(false)}>
                <BellRinging01 className="size-4" aria-hidden="true" />
                {saving ? "Finishing..." : "Start Spotting"}
              </Button>
            </div>
          </div>
        ) : null}
      </div>

      {/* Request a Setting -> Prediction Lab Modal */}
      <NativeDialog
        open={requestOpen}
        onClose={() => setRequestOpen(false)}
        title="Request a Setting"
        subtitle="Your idea goes straight into Plane Alerts Prediction Lab for review."
      >
        <form onSubmit={handleSubmitSettingRequest} className="space-y-4">
          <div>
            <label className="text-xs text-[#9aa3b8]">Setting Title</label>
            <input
              required
              placeholder="e.g. Quiet hours on weekdays"
              value={reqTitle}
              onChange={(e) => setReqTitle(e.target.value)}
              className="mt-1 w-full rounded-lg border border-[#272c3d] bg-[#09090b] px-3 py-2 text-sm text-[#f4f4f8]"
            />
          </div>
          <div>
            <label className="text-xs text-[#9aa3b8]">How should it work?</label>
            <textarea
              rows={3}
              placeholder="Describe what you want Plane Alerts to do..."
              value={reqDesc}
              onChange={(e) => setReqDesc(e.target.value)}
              className="mt-1 w-full rounded-lg border border-[#272c3d] bg-[#09090b] px-3 py-2 text-sm text-[#f4f4f8]"
            />
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" onClick={() => setRequestOpen(false)}>Cancel</Button>
            <Button type="submit" disabled={sendingReq}>
              {sendingReq ? "Submitting..." : "Send to Prediction Lab"}
            </Button>
          </div>
        </form>
      </NativeDialog>
    </div>
  );
}
