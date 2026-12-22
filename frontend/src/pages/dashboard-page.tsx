import React, { useCallback, useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import {
  BellRinging01,
  Check,
  CheckCircle,
  Clock,
  Compass03,
  FilterLines,
  HelpCircle,
  InfoCircle,
  LogOut01,
  Mail01,
  MarkerPin01,
  Plane,
  Plus,
  RefreshCw01,
  Send01,
  Server01,
  ShieldTick,
  Stars02,
  Trash01,
  Trophy01,
  XClose,
} from "@untitledui/icons";
import { apiDelete, apiGet, apiPatch, apiPost, urlBase64ToUint8Array } from "@/utils/api-client";
import { useAuth } from "@/providers/auth-context";
import { Badge, Button, Card, ToastBanner, ToggleSwitch } from "@/components/base/ui-primitives";
import { PushGuideModal } from "@/components/application/push-guide-modal";
import { PlaneInfoData, PlaneInfoDrawer, PlaneLinks } from "@/components/application/plane-info-drawer";
import { OnboardingWizard } from "@/components/application/onboarding-wizard";
import {
  AiProfileBuilderBar,
  AirlineAndConditionsPanel,
  SmartLocationCard,
} from "@/components/application/smart-profile-controls";

type TabId = "overview" | "profiles" | "push" | "summary" | "nodes" | "email";

const VALID_TABS: TabId[] = ["overview", "profiles", "push", "summary", "nodes", "email"];

const COMMON_IANA_TIMEZONES = [
  "UTC",
  "Europe/Istanbul",
  "Europe/London",
  "Europe/Berlin",
  "Europe/Paris",
  "Europe/Amsterdam",
  "Europe/Madrid",
  "Europe/Rome",
  "Europe/Warsaw",
  "America/New_York",
  "America/Chicago",
  "America/Denver",
  "America/Los_Angeles",
  "America/Toronto",
  "America/Sao_Paulo",
  "Asia/Dubai",
  "Asia/Riyadh",
  "Asia/Kolkata",
  "Asia/Singapore",
  "Asia/Tokyo",
  "Asia/Seoul",
  "Australia/Sydney",
  "Pacific/Auckland",
];

function resolveTabFromRoute(pathname: string, tabParam: string | null): TabId {
  if (tabParam && VALID_TABS.includes(tabParam as TabId)) {
    return tabParam as TabId;
  }
  const p = pathname.toLowerCase();
  if (p.startsWith("/summaries") || p.startsWith("/settings/rarity") || p.startsWith("/settings/summary")) {
    return "summary";
  }
  if (p.startsWith("/settings/profiles") || p.startsWith("/settings/location")) {
    return "profiles";
  }
  if (p.startsWith("/settings/push") || p.startsWith("/settings/telegram")) {
    return "push";
  }
  if (p.startsWith("/settings/nodes")) {
    return "nodes";
  }
  if (p.startsWith("/settings/email") || p.startsWith("/settings/smtp")) {
    return "email";
  }
  return "overview";
}

function formatSavedTime(): string {
  try {
    return new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch {
    return "just now";
  }
}

interface ProfileFilterConfig {
  selected_categories: string[];
  custom_aircraft: string[];
  disabled_types: string[];
}

interface CategoryCatalogItem {
  name: string;
  description: string;
  sample_codes: string[];
  total_codes: number;
}

interface ProfileRow {
  id: string;
  name: string;
  is_active: boolean;
  latitude: number | null;
  longitude: number | null;
  radius_km: number;
  min_alt_ft: number | null;
  max_alt_ft: number | null;
  min_elevation_deg: number | null;
  notifications_enabled: boolean;
  location_mode?: string;
  location_interval_minutes?: number;
  filter?: ProfileFilterConfig;
  rules?: {
    excluded_airlines?: string[];
    excluded_airlines_by_type?: Record<string, string[]>;
    custom_predicates?: Record<string, unknown>[];
    poor_conditions_mode?: "suppress" | "alert_with_warning";
    is_custom_profile?: boolean;
    custom_summary?: string[];
  };
}

const POPULAR_CUSTOM_ICAOS = ["A388", "B744", "B748", "B77W", "A35K", "A124", "C17", "F35", "GLEX", "B52"];
const COMMON_EXCLUDED_ICAOS = ["B738", "A320", "A321", "A20N", "C172", "P28A"];

const PLANE_FILTER_PRESETS: { id: string; label: string; categories: string[] }[] = [
  { id: "all", label: "All Aircraft", categories: ["All Aircraft"] },
  {
    id: "rare_heavy",
    label: "Rare & Heavy Spotter",
    categories: ["Military", "Large Airliners", "Cargo", "Government", "Experimental"],
  },
  { id: "mil_gov", label: "Military & Gov", categories: ["Military", "Government"] },
  { id: "widebody", label: "Widebody & Cargo", categories: ["Large Airliners", "Cargo"] },
  { id: "biz_vip", label: "Business & VIP", categories: ["Business Jets", "VIP Aircraft"] },
];

interface PushSubRow {
  id: string;
  device_label: string;
  platform: string;
  browser: string;
  is_active: number;
  last_push_at: string | null;
  last_error: string;
}

interface RarityConfig {
  preset: string;
  min_rarity_score: number;
  categories: string[];
  always_rare_types: string[];
  always_rare_prefixes: string[];
  ignore_types: string[];
  novelty_window_days: number;
}

interface SummaryConfig {
  enabled: boolean;
  send_local_time: string;
  timezone: string;
  deliver_push: boolean;
  deliver_email: boolean;
  max_planes: number;
  include_ai_narrative: boolean;
  last_sent_local_date: string | null;
}

interface SummaryArchiveRow {
  id: string;
  local_date: string;
  plane_count: number;
  ai_narrative: string;
  push_status: string;
  email_status: string;
  top_planes: { callsign: string; aircraft_type: string; local_time: string; rarity_score: number; rarity_reasons: string[] }[];
}

interface PassRow {
  id: string;
  icao_hex: string;
  callsign: string;
  registration?: string;
  aircraft_type: string;
  operator?: string;
  category: string;
  cpa_km: number | null;
  min_alt_ft: number | null;
  max_elevation_deg?: number | null;
  rarity_score: number;
  rarity_reasons: string[];
  spotted_at_utc: string;
  links?: PlaneLinks;
}

interface Next60Row {
  id: string;
  callsign: string;
  icao_hex: string;
  aircraft_type: string;
  registration: string;
  operator: string;
  category: string;
  minutes: number;
  eta_seconds: number;
  bucket: "0–15" | "15–30" | "30–60";
  closest_km: number | null;
  altitude_ft: number | null;
  ground_speed_kt: number | null;
  heading_deg: number | null;
  confidence: string;
  source: string;
  source_detail: string;
  stage: string;
  history_days: number;
  predicted_cpa_at: string;
  links?: PlaneLinks;
}

interface Next60Response {
  generated_at: string;
  profile: { id: string; name: string; latitude: number; longitude: number; radius_km: number } | null;
  rows: Next60Row[];
  count: number;
}

interface NodeRow {
  id: string;
  node_name: string;
  lan_url: string;
  exposure_mode: string;
  is_online: number;
  display_handle: string;
  region_label: string;
  public_opt_in: number;
  score: number;
  total_passes_detected: number;
  total_rare_passes: number;
}

interface UserEmailProvRow {
  id: string;
  name: string;
  provider_type: string;
  enabled: boolean;
  from_email: string;
  has_secrets: boolean;
  last_error: string;
}

export function DashboardPage() {
  const { user, loading, logout, refresh } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const [tab, setTab] = useState<TabId>(() => resolveTabFromRoute(location.pathname, searchParams.get("tab")));
  const [toast, setToast] = useState<{ id: number; tone: "success" | "error"; text: string } | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  const [guideOpen, setGuideOpen] = useState(false);
  const [modalFeedback, setModalFeedback] = useState<{ tone: "success" | "error"; text: string } | null>(null);
  const [dataLoading, setDataLoading] = useState(true);
  const [dataError, setDataError] = useState("");

  // Data slices
  const [profiles, setProfiles] = useState<ProfileRow[]>([]);
  const [availableCategories, setAvailableCategories] = useState<string[]>([]);
  const [categoryCatalog, setCategoryCatalog] = useState<CategoryCatalogItem[]>([]);
  const [selectedProfileId, setSelectedProfileId] = useState<string | null>(null);
  const [filterCategories, setFilterCategories] = useState<string[]>(["All Aircraft"]);
  const [filterCustomTypes, setFilterCustomTypes] = useState<string[]>([]);
  const [filterDisabledTypes, setFilterDisabledTypes] = useState<string[]>([]);
  const [customIcaoDraft, setCustomIcaoDraft] = useState("");
  const [disabledIcaoDraft, setDisabledIcaoDraft] = useState("");
  const [filterMinAlt, setFilterMinAlt] = useState("");
  const [filterMaxAlt, setFilterMaxAlt] = useState("");
  const [filterMinElev, setFilterMinElev] = useState("");
  const [filterAlertsEnabled, setFilterAlertsEnabled] = useState(true);
  const [filterExcludedAirlines, setFilterExcludedAirlines] = useState<string[]>([]);
  const [filterExcludedByType, setFilterExcludedByType] = useState<Record<string, string[]>>({});
  const [filterPoorConditionsMode, setFilterPoorConditionsMode] = useState<"suppress" | "alert_with_warning">("alert_with_warning");
  const [onboardingNeeded, setOnboardingNeeded] = useState(false);
  const [onboardingState, setOnboardingState] = useState<Record<string, unknown>>({});
  const [showFullPassHistory, setShowFullPassHistory] = useState(false);
  const [savingPlaneFilter, setSavingPlaneFilter] = useState(false);
  const planeFilterSectionRef = useRef<HTMLDivElement | null>(null);
  const [subs, setSubs] = useState<PushSubRow[]>([]);
  const [legacyTg, setLegacyTg] = useState<{ linked: boolean; enabled: boolean; link?: { telegram_username: string; telegram_user_id: number } }>({ linked: false, enabled: false });
  const [rarity, setRarity] = useState<RarityConfig | null>(null);
  const [summaryCfg, setSummaryCfg] = useState<SummaryConfig | null>(null);
  const [summaryHistory, setSummaryHistory] = useState<SummaryArchiveRow[]>([]);
  const [passes, setPasses] = useState<PassRow[]>([]);
  const [next60, setNext60] = useState<Next60Response | null>(null);
  const [next60Loading, setNext60Loading] = useState(false);
  const [next60Bucket, setNext60Bucket] = useState<"all" | "0–15" | "15–30" | "30–60">("all");
  const [selectedPlane, setSelectedPlane] = useState<PlaneInfoData | null>(null);
  const [planeDrawerOpen, setPlaneDrawerOpen] = useState(false);
  const [planeDrawerLoading, setPlaneDrawerLoading] = useState(false);
  const [planeDrawerError, setPlaneDrawerError] = useState("");
  const planeFetchSeqRef = useRef(0);
  const lastDeepLinkKeyRef = useRef("");
  const [nodes, setNodes] = useState<NodeRow[]>([]);
  const [emailProvs, setEmailProvs] = useState<UserEmailProvRow[]>([]);
  const [hostedFrom, setHostedFrom] = useState("planealerts-summary@mail.xtenrore.com");

  // Form states (neutral 0, 0 defaults until user sets GPS or specific coordinates)
  const [newProfName, setNewProfName] = useState("Home Horizon");
  const [newProfLat, setNewProfLat] = useState("0");
  const [newProfLon, setNewProfLon] = useState("0");
  const [newProfRadius, setNewProfRadius] = useState("15");
  const [locatingGps, setLocatingGps] = useState(false);

  const [alwaysRareInput, setAlwaysRareInput] = useState("");
  const [ignoreInput, setIgnoreInput] = useState("");
  const [previewResult, setPreviewResult] = useState<{ narrative: string; plane_count: number; local_date: string } | null>(null);

  const [pairCode, setPairCode] = useState("");
  const [pairHandle, setPairHandle] = useState("");
  const [pairRegion, setPairRegion] = useState("");
  const [pairPublic, setPairPublic] = useState(true);

  const [smtpName, setSmtpName] = useState("My Custom SMTP");
  const [smtpType, setSmtpType] = useState<"custom_smtp" | "resend" | "brevo">("custom_smtp");
  const [smtpFrom, setSmtpFrom] = useState("");
  const [smtpHost, setSmtpHost] = useState("");
  const [smtpPort, setSmtpPort] = useState("587");
  const [smtpUser, setSmtpUser] = useState("");
  const [smtpSecret, setSmtpSecret] = useState("");

  const [enablingPush, setEnablingPush] = useState(false);
  const [testingPush, setTestingPush] = useState(false);
  const [savingProfile, setSavingProfile] = useState(false);
  const [planeFilterSavedMsg, setPlaneFilterSavedMsg] = useState("");
  const [savingSummary, setSavingSummary] = useState(false);
  const [summarySavedMsg, setSummarySavedMsg] = useState("");
  const [previewingSummary, setPreviewingSummary] = useState(false);
  const [sendingSummary, setSendingSummary] = useState(false);
  const [savingRarity, setSavingRarity] = useState(false);
  const [raritySavedMsg, setRaritySavedMsg] = useState("");
  const [pairingNode, setPairingNode] = useState(false);
  const [savingEmail, setSavingEmail] = useState(false);
  const [emailSavedMsg, setEmailSavedMsg] = useState("");
  const [testingEmail, setTestingEmail] = useState(false);
  const [busyRowId, setBusyRowId] = useState<string | null>(null);
  const [activatingProfileId, setActivatingProfileId] = useState<string | null>(null);
  const [deletingProfileId, setDeletingProfileId] = useState<string | null>(null);
  const [confirmDeleteProfileId, setConfirmDeleteProfileId] = useState<string | null>(null);

  const notify = useCallback((tone: "success" | "error", text: string) => {
    const id = Date.now() + Math.random();
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    setToast({ id, tone, text });
    toastTimerRef.current = window.setTimeout(() => {
      setToast((cur) => (cur?.id === id ? null : cur));
      toastTimerRef.current = null;
    }, 5200);
  }, []);

  useEffect(() => {
    return () => {
      if (toastTimerRef.current !== null) {
        window.clearTimeout(toastTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    setTab(resolveTabFromRoute(location.pathname, searchParams.get("tab")));
  }, [location.pathname, searchParams]);

  const hydrateProfileFilter = useCallback((prof: ProfileRow | null) => {
    if (!prof) {
      setSelectedProfileId(null);
      setFilterCategories(["All Aircraft"]);
      setFilterCustomTypes([]);
      setFilterDisabledTypes([]);
      setFilterExcludedAirlines([]);
      setFilterExcludedByType({});
      setFilterPoorConditionsMode("alert_with_warning");
      setFilterMinAlt("");
      setFilterMaxAlt("");
      setFilterMinElev("");
      setFilterAlertsEnabled(true);
      return;
    }
    setSelectedProfileId(prof.id);
    const flt = prof.filter || { selected_categories: [], custom_aircraft: [], disabled_types: [] };
    setFilterCategories(flt.selected_categories?.length ? flt.selected_categories : flt.custom_aircraft?.length ? [] : ["All Aircraft"]);
    setFilterCustomTypes(flt.custom_aircraft || []);
    setFilterDisabledTypes(flt.disabled_types || []);
    setFilterExcludedAirlines(prof.rules?.excluded_airlines || []);
    setFilterExcludedByType(prof.rules?.excluded_airlines_by_type || {});
    setFilterPoorConditionsMode(
      prof.rules?.poor_conditions_mode === "suppress" ? "suppress" : "alert_with_warning"
    );
    setFilterMinAlt(prof.min_alt_ft !== null && prof.min_alt_ft !== undefined ? String(prof.min_alt_ft) : "");
    setFilterMaxAlt(prof.max_alt_ft !== null && prof.max_alt_ft !== undefined ? String(prof.max_alt_ft) : "");
    setFilterMinElev(prof.min_elevation_deg !== null && prof.min_elevation_deg !== undefined ? String(prof.min_elevation_deg) : "");
    setFilterAlertsEnabled(Boolean(prof.notifications_enabled));
  }, []);

  const loadNext60 = useCallback(async () => {
    setNext60Loading(true);
    try {
      const res = await apiGet<Next60Response>("/api/v7/me/next60");
      setNext60(res);
    } catch {
      // keep previous next60 snapshot on transient poll errors
    } finally {
      setNext60Loading(false);
    }
  }, []);

  const openPlaneInfo = useCallback(async (seed: PlaneInfoData) => {
    const seq = ++planeFetchSeqRef.current;
    setSelectedPlane(seed);
    setPlaneDrawerOpen(true);
    setPlaneDrawerError("");

    const qp = new URLSearchParams();
    if (seed.pass_id) qp.set("pass_id", seed.pass_id);
    if (seed.icao_hex) qp.set("icao_hex", seed.icao_hex);
    if (seed.callsign && seed.callsign !== "Unknown") qp.set("callsign", seed.callsign);
    if (!qp.toString()) {
      setPlaneDrawerLoading(false);
      return;
    }

    setPlaneDrawerLoading(true);
    try {
      const res = await apiGet<{ plane: PlaneInfoData; found_in_db: boolean; is_live: boolean }>(
        `/api/v7/me/plane-info?${qp.toString()}`
      );
      if (planeFetchSeqRef.current !== seq) return;
      const p = res.plane;
      setSelectedPlane({
        ...seed,
        ...p,
        callsign: p.callsign && p.callsign !== "Unknown" ? p.callsign : seed.callsign,
        aircraft_type: p.aircraft_type && p.aircraft_type !== "Unknown" ? p.aircraft_type : seed.aircraft_type,
        registration: p.registration || seed.registration,
        operator: p.operator || seed.operator,
        category: p.category && p.category !== "Commercial" ? p.category : seed.category || p.category,
        cpa_km: p.cpa_km ?? seed.cpa_km,
        eta_seconds: p.eta_seconds ?? seed.eta_seconds,
        altitude_ft: p.altitude_ft ?? seed.altitude_ft ?? seed.min_alt_ft,
        ground_speed_kt: p.ground_speed_kt ?? seed.ground_speed_kt,
        heading_deg: p.heading_deg ?? seed.heading_deg,
        source: seed.source || p.source,
        source_detail: seed.source_detail || p.source_detail,
        confidence: p.confidence || seed.confidence,
        links: p.links || seed.links,
      });
    } catch {
      if (planeFetchSeqRef.current !== seq) return;
      setPlaneDrawerError("Showing cached flight details — live telemetry could not be refreshed right now.");
    } finally {
      if (planeFetchSeqRef.current === seq) {
        setPlaneDrawerLoading(false);
      }
    }
  }, []);

  const closePlaneDrawer = useCallback(() => {
    setPlaneDrawerOpen(false);
    if (
      searchParams.has("plane") ||
      searchParams.has("pass_id") ||
      searchParams.has("icao") ||
      searchParams.has("callsign")
    ) {
      const next = new URLSearchParams(searchParams);
      for (const k of ["plane", "pass_id", "icao", "callsign", "type", "reg", "cpa", "alt", "gs", "eta"]) {
        next.delete(k);
      }
      setSearchParams(next, { replace: true });
    }
  }, [searchParams, setSearchParams]);

  const loadAll = useCallback(async () => {
    setDataLoading(true);
    setDataError("");
    const results = await Promise.allSettled([
      apiGet<{ profiles: ProfileRow[]; available_categories: string[]; category_catalog?: CategoryCatalogItem[] }>("/api/v7/me/profiles"),
      apiGet<{ subscriptions: PushSubRow[] }>("/api/v7/push/subscriptions"),
      apiGet<{ linked: boolean; enabled: boolean; link?: { telegram_username: string; telegram_user_id: number } }>("/api/v7/push/legacy-telegram"),
      apiGet<{ rarity: RarityConfig }>("/api/v7/me/rarity"),
      apiGet<{ settings: SummaryConfig }>("/api/v7/me/daily-summary"),
      apiGet<{ items: SummaryArchiveRow[] }>("/api/v7/me/daily-summary/history"),
      apiGet<{ items: PassRow[] }>(
        showFullPassHistory ? "/api/v7/me/passes?limit=40" : "/api/v7/me/passes?limit=25&max_age_minutes=20"
      ),
      apiGet<{ nodes: NodeRow[] }>("/api/v7/nodes"),
      apiGet<{ providers: UserEmailProvRow[]; hosted_default_from: string }>("/api/v7/me/email-providers"),
      apiGet<Next60Response>("/api/v7/me/next60"),
      apiGet<{ needs_onboarding: boolean; state: Record<string, unknown> }>("/api/v7/me/onboarding"),
    ]);

    const [pR, subR, tgR, rR, sR, hR, passR, nR, eR, n60R, obR] = results;

    if (pR.status === "fulfilled") {
      const pRes = pR.value;
      const loadedProfiles = pRes.profiles || [];
      setProfiles(loadedProfiles);
      setAvailableCategories(pRes.available_categories || []);
      setCategoryCatalog(
        pRes.category_catalog && pRes.category_catalog.length > 0
          ? pRes.category_catalog
          : ["All Aircraft", ...(pRes.available_categories || [])].map((name) => ({
              name,
              description: "",
              sample_codes: [],
              total_codes: 0,
            }))
      );
      setSelectedProfileId((curId) => {
        const match =
          loadedProfiles.find((p) => p.id === curId) ||
          loadedProfiles.find((p) => p.is_active) ||
          loadedProfiles[0] ||
          null;
        if (match) {
          hydrateProfileFilter(match);
          return match.id;
        }
        return null;
      });
    }
    if (subR.status === "fulfilled") setSubs(subR.value.subscriptions || []);
    if (tgR.status === "fulfilled") setLegacyTg(tgR.value);
    if (rR.status === "fulfilled") {
      setRarity(rR.value.rarity);
      setAlwaysRareInput((rR.value.rarity.always_rare_types || []).join(", "));
      setIgnoreInput((rR.value.rarity.ignore_types || []).join(", "));
    }
    if (sR.status === "fulfilled") setSummaryCfg(sR.value.settings);
    if (hR.status === "fulfilled") setSummaryHistory(hR.value.items || []);
    if (passR.status === "fulfilled") setPasses(passR.value.items || []);
    if (nR.status === "fulfilled") setNodes(nR.value.nodes || []);
    if (eR.status === "fulfilled") {
      setEmailProvs(eR.value.providers || []);
      setHostedFrom(eR.value.hosted_default_from || "planealerts-summary@mail.xtenrore.com");
    }
    if (n60R.status === "fulfilled") {
      setNext60(n60R.value);
    }
    if (obR && obR.status === "fulfilled") {
      setOnboardingNeeded(Boolean(obR.value.needs_onboarding));
      setOnboardingState(obR.value.state || {});
    }

    const failures = results.filter((r) => r.status === "rejected");
    if (failures.length === results.length) {
      setDataError("Could not reach Plane Alerts server. Check your connection and retry.");
    }
    setDataLoading(false);
  }, [hydrateProfileFilter, showFullPassHistory]);

  useEffect(() => {
    if (!loading && !user) {
      const fullDest = `${location.pathname}${location.search || ""}`;
      const authTarget =
        location.search && fullDest.startsWith("/app")
          ? `/auth?next=${encodeURIComponent(fullDest)}`
          : "/auth";
      navigate(authTarget, { replace: true });
    } else if (user) {
      void loadAll();
    }
  }, [loading, user, navigate, loadAll, location.pathname, location.search]);

  // Auto-refresh Next 60 every 30s + client-side 5s live auto-pruning of passed planes (no Refresh click needed!)
  useEffect(() => {
    if (!user || tab !== "overview") return;
    const pollId = window.setInterval(() => {
      void loadNext60();
    }, 30_000);
    const pruneId = window.setInterval(() => {
      const nowMs = Date.now();
      setNext60((prev) => {
        if (!prev || !prev.rows?.length) return prev;
        const alive = prev.rows
          .map((r) => {
            const cpaMs = Date.parse(r.predicted_cpa_at);
            if (Number.isNaN(cpaMs)) return r;
            const remS = Math.round((cpaMs - nowMs) / 1000);
            if (remS <= 0) return null;
            const mins = Math.max(1, Math.round(remS / 60));
            const bucket: Next60Row["bucket"] = mins <= 15 ? "0–15" : mins <= 30 ? "15–30" : "30–60";
            return { ...r, eta_seconds: remS, minutes: mins, bucket };
          })
          .filter((x): x is Next60Row => x !== null);
        if (alive.length === prev.rows.length) return prev;
        return { ...prev, rows: alive, count: alive.length };
      });
      if (!showFullPassHistory) {
        const cutoffMs = nowMs - 20 * 60 * 1000;
        setPasses((prev) => prev.filter((p) => {
          const ts = Date.parse(p.spotted_at_utc);
          return Number.isNaN(ts) || ts >= cutoffMs;
        }));
      }
    }, 5_000);
    return () => {
      window.clearInterval(pollId);
      window.clearInterval(pruneId);
    };
  }, [user, tab, loadNext60, showFullPassHistory]);

  // Open Plane Info drawer automatically when arriving from a Web Push notification click
  useEffect(() => {
    if (!user) return;
    const hasPlaneTrigger =
      searchParams.get("plane") === "1" ||
      Boolean(searchParams.get("pass_id")) ||
      (Boolean(searchParams.get("icao")) && !searchParams.get("feedback"));
    if (!hasPlaneTrigger) {
      lastDeepLinkKeyRef.current = "";
      return;
    }
    const key = searchParams.toString();
    if (lastDeepLinkKeyRef.current === key) return;
    lastDeepLinkKeyRef.current = key;

    const passId = searchParams.get("pass_id") || "";
    const icao = (searchParams.get("icao") || "").toUpperCase();
    const callsign = (searchParams.get("callsign") || icao || "Aircraft").toUpperCase();
    const type = (searchParams.get("type") || "").toUpperCase();
    const reg = (searchParams.get("reg") || "").toUpperCase();
    const cpaRaw = searchParams.get("cpa");
    const altRaw = searchParams.get("alt");
    const gsRaw = searchParams.get("gs");
    const etaRaw = searchParams.get("eta");

    void openPlaneInfo({
      pass_id: passId || undefined,
      icao_hex: icao || undefined,
      callsign,
      aircraft_type: type || undefined,
      registration: reg || undefined,
      cpa_km: cpaRaw !== null && !Number.isNaN(Number(cpaRaw)) ? Number(cpaRaw) : null,
      altitude_ft: altRaw !== null && !Number.isNaN(Number(altRaw)) ? Number(altRaw) : null,
      ground_speed_kt: gsRaw !== null && !Number.isNaN(Number(gsRaw)) ? Number(gsRaw) : null,
      eta_seconds: etaRaw !== null && !Number.isNaN(Number(etaRaw)) ? Number(etaRaw) : null,
      is_live: etaRaw !== null,
      stage: "spotted",
    });
  }, [user, searchParams, openPlaneInfo]);

  // Also handle Service Worker postMessage when clicking a push notification with app already open
  useEffect(() => {
    if (!user || !("serviceWorker" in navigator)) return;
    const onMessage = (event: MessageEvent) => {
      const msg = event.data;
      if (!msg || msg.type !== "OPEN_PLANE_INFO") return;
      const d = msg.data || {};
      const callsign = String(d.callsign || d.icao_hex || "Aircraft").toUpperCase();
      setTab("overview");
      void openPlaneInfo({
        pass_id: d.pass_id ? String(d.pass_id) : undefined,
        icao_hex: d.icao_hex ? String(d.icao_hex).toUpperCase() : undefined,
        callsign,
        aircraft_type: d.aircraft_type ? String(d.aircraft_type).toUpperCase() : undefined,
        registration: d.registration ? String(d.registration).toUpperCase() : undefined,
        operator: d.operator ? String(d.operator) : undefined,
        cpa_km: typeof d.cpa_km === "number" ? d.cpa_km : null,
        altitude_ft: typeof d.altitude_ft === "number" ? d.altitude_ft : null,
        ground_speed_kt: typeof d.ground_speed_kt === "number" ? d.ground_speed_kt : null,
        eta_seconds: typeof d.eta_seconds === "number" ? d.eta_seconds : null,
        rarity_score: typeof d.rarity_score === "number" ? d.rarity_score : null,
        rarity_reasons: Array.isArray(d.rarity_reasons) ? d.rarity_reasons : undefined,
        is_live: true,
        stage: d.stage ? String(d.stage) : "live",
      });
    };
    navigator.serviceWorker.addEventListener("message", onMessage);
    return () => navigator.serviceWorker.removeEventListener("message", onMessage);
  }, [user, openPlaneInfo]);

  const switchTab = (next: TabId) => {
    setTab(next);
    if (location.pathname !== "/app") {
      navigate(`/app?tab=${next}`, { replace: true });
    } else {
      setSearchParams({ tab: next }, { replace: true });
    }
  };

  const handleEnablePush = async () => {
    setEnablingPush(true);
    setModalFeedback(null);
    try {
      if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
        throw new Error("This browser does not support Web Push. Open our Guide Me Through steps.");
      }
      const perm = await Notification.requestPermission();
      if (perm !== "granted") {
        throw new Error(`Notification permission was ${perm}. Check browser settings.`);
      }
      const reg = await navigator.serviceWorker.register("/sw.js");
      await navigator.serviceWorker.ready;
      const vk = await apiGet<{ public_key: string }>("/api/v7/push/vapid-public-key");
      const subscription = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vk.public_key) as BufferSource,
      });
      const json = subscription.toJSON();
      if (!json.endpoint || !json.keys?.p256dh || !json.keys?.auth) {
        throw new Error("Browser returned an incomplete push subscription.");
      }
      await apiPost("/api/v7/push/subscribe", {
        endpoint: json.endpoint,
        keys: { p256dh: json.keys.p256dh, auth: json.keys.auth },
      });
      const msg = "Native push notifications enabled on this device!";
      notify("success", msg);
      setModalFeedback({ tone: "success", text: msg });
      await Promise.all([loadAll(), refresh()]);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Could not subscribe to push.";
      notify("error", msg);
      setModalFeedback({ tone: "error", text: msg });
    } finally {
      setEnablingPush(false);
    }
  };

  const handleTestPush = async () => {
    setTestingPush(true);
    setModalFeedback(null);
    try {
      const res = await apiPost<{ ok: boolean; result: { delivered: number; failed: number } }>("/api/v7/push/test", {});
      if (res.ok) {
        const msg = `Test push delivered to ${res.result.delivered} device(s).`;
        notify("success", msg);
        setModalFeedback({ tone: "success", text: msg });
      } else {
        const msg = "Push test did not reach an active device. Check your push guide.";
        notify("error", msg);
        setModalFeedback({ tone: "error", text: msg });
      }
      await loadAll();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Test push failed.";
      notify("error", msg);
      setModalFeedback({ tone: "error", text: msg });
    } finally {
      setTestingPush(false);
    }
  };

  const parseIcaoTokens = (raw: string): string[] =>
    raw
      .split(/[\s,;]+/)
      .map((s) => s.trim().toUpperCase())
      .filter((s) => /^[A-Z0-9]{2,4}$/.test(s));

  const toggleFilterCategory = (catName: string) => {
    if (catName === "All Aircraft") {
      setFilterCategories(["All Aircraft"]);
      return;
    }
    setFilterCategories((prev) => {
      const withoutAll = prev.filter((c) => c !== "All Aircraft");
      return withoutAll.includes(catName)
        ? withoutAll.filter((c) => c !== catName)
        : [...withoutAll, catName];
    });
  };

  const addCustomIcaos = (raw: string) => {
    const tokens = parseIcaoTokens(raw);
    if (tokens.length === 0) {
      notify("error", "Enter 2–4 character ICAO aircraft codes (e.g. A388, B77W, C17, A124).");
      return;
    }
    setFilterCustomTypes((prev) => Array.from(new Set([...prev, ...tokens])));
    setFilterCategories((prev) => prev.filter((c) => c !== "All Aircraft"));
    setCustomIcaoDraft("");
  };

  const addDisabledIcaos = (raw: string) => {
    const tokens = parseIcaoTokens(raw);
    if (tokens.length === 0) {
      notify("error", "Enter 2–4 character ICAO codes to exclude (e.g. B738, A320, C172).");
      return;
    }
    setFilterDisabledTypes((prev) => Array.from(new Set([...prev, ...tokens])));
    setDisabledIcaoDraft("");
  };

  const buildFilterPayload = () => {
    const existingProfile = profiles.find((p) => p.id === selectedProfileId);
    const existingPreds = existingProfile?.rules?.custom_predicates || [];
    const hasCustom =
      existingPreds.length > 0 ||
      filterExcludedAirlines.length > 0 ||
      Object.keys(filterExcludedByType).length > 0;
    return {
      filter: {
        selected_categories: filterCategories,
        custom_aircraft: filterCustomTypes,
        disabled_types: filterDisabledTypes,
      },
      rules: {
        ...(existingProfile?.rules || {}),
        excluded_airlines: filterExcludedAirlines,
        excluded_airlines_by_type: filterExcludedByType,
        poor_conditions_mode: filterPoorConditionsMode,
        custom_predicates: existingPreds,
        is_custom_profile: hasCustom || Boolean(existingProfile?.rules?.is_custom_profile),
      },
      min_alt_ft: filterMinAlt.trim() ? parseInt(filterMinAlt.trim(), 10) : null,
      max_alt_ft: filterMaxAlt.trim() ? parseInt(filterMaxAlt.trim(), 10) : null,
      min_elevation_deg: filterMinElev.trim() ? parseFloat(filterMinElev.trim()) : null,
      notifications_enabled: filterAlertsEnabled,
    };
  };

  const handleCreateProfile = async (e: React.FormEvent) => {
    e.preventDefault();
    const latNum = parseFloat(newProfLat);
    const lonNum = parseFloat(newProfLon);
    const radNum = parseFloat(newProfRadius);
    if (Number.isNaN(latNum) || latNum < -90 || latNum > 90) {
      notify("error", "Latitude must be a number between -90 and 90.");
      return;
    }
    if (Number.isNaN(lonNum) || lonNum < -180 || lonNum > 180) {
      notify("error", "Longitude must be a number between -180 and 180.");
      return;
    }
    setSavingProfile(true);
    try {
      const res = await apiPost<{ profile: ProfileRow }>("/api/v7/me/profiles", {
        name: newProfName.trim(),
        latitude: latNum,
        longitude: lonNum,
        radius_km: Number.isNaN(radNum) ? 15 : radNum,
        ...buildFilterPayload(),
        activate: true,
      });
      if (res.profile) {
        hydrateProfileFilter(res.profile);
      }
      notify("success", `Profile "${newProfName.trim()}" saved & activated with your plane filter.`);
      await loadAll();
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not save profile.");
    } finally {
      setSavingProfile(false);
    }
  };

  const handleSavePlaneFilter = async () => {
    const targetId = selectedProfileId || profiles.find((p) => p.is_active)?.id || profiles[0]?.id;
    if (!targetId) {
      notify("error", "Create a spotting location profile above first — your chosen planes will attach automatically.");
      return;
    }
    if (filterCategories.length === 0 && filterCustomTypes.length === 0) {
      notify("error", "Pick at least one aircraft category (or All Aircraft) or add a custom ICAO code.");
      return;
    }
    setSavingPlaneFilter(true);
    setPlaneFilterSavedMsg("");
    try {
      const res = await apiPatch<{ profile: ProfileRow }>(`/api/v7/me/profiles/${targetId}`, buildFilterPayload());
      if (res.profile) {
        hydrateProfileFilter(res.profile);
      }
      const msg = `Saved at ${formatSavedTime()}`;
      setPlaneFilterSavedMsg(msg);
      notify("success", `Aircraft alert filter saved for "${res.profile?.name || "profile"}".`);
      await loadAll();
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not save aircraft alert filter.");
    } finally {
      setSavingPlaneFilter(false);
    }
  };

  const handleSaveRarity = async (nextRarity: RarityConfig) => {
    setSavingRarity(true);
    setRaritySavedMsg("");
    try {
      const parsedAlways = alwaysRareInput
        .split(/[\s,;]+/)
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean);
      const parsedIgnore = ignoreInput
        .split(/[\s,;]+/)
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean);
      const res = await apiPatch<{ rarity: RarityConfig }>("/api/v7/me/rarity", {
        preset: nextRarity.preset,
        min_rarity_score: nextRarity.min_rarity_score,
        categories: nextRarity.categories,
        always_rare_types: parsedAlways,
        always_rare_prefixes: nextRarity.always_rare_prefixes || [],
        ignore_types: parsedIgnore,
        novelty_window_days: nextRarity.novelty_window_days || 30,
      });
      setRarity(res.rarity);
      setAlwaysRareInput((res.rarity.always_rare_types || []).join(", "));
      setIgnoreInput((res.rarity.ignore_types || []).join(", "));
      setRaritySavedMsg(`Saved at ${formatSavedTime()}`);
      notify("success", "Per-user rarity rules saved.");
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not save rarity rules.");
    } finally {
      setSavingRarity(false);
    }
  };

  const handleUpdateSummary = async (patch: Partial<SummaryConfig>) => {
    setSavingSummary(true);
    setSummarySavedMsg("");
    try {
      const cleanPayload: Record<string, unknown> = {};
      if (patch.enabled !== undefined) cleanPayload.enabled = patch.enabled;
      if (patch.send_local_time !== undefined) {
        cleanPayload.send_local_time = String(patch.send_local_time).trim().slice(0, 5);
      }
      if (patch.timezone !== undefined) cleanPayload.timezone = String(patch.timezone).trim();
      if (patch.deliver_push !== undefined) cleanPayload.deliver_push = patch.deliver_push;
      if (patch.deliver_email !== undefined) cleanPayload.deliver_email = patch.deliver_email;
      if (patch.max_planes !== undefined) cleanPayload.max_planes = patch.max_planes;
      if (patch.include_ai_narrative !== undefined) cleanPayload.include_ai_narrative = patch.include_ai_narrative;

      const res = await apiPatch<{ settings: SummaryConfig }>("/api/v7/me/daily-summary", cleanPayload);
      setSummaryCfg(res.settings);
      setSummarySavedMsg(`Saved (${res.settings.send_local_time} · ${res.settings.timezone}) at ${formatSavedTime()}`);
      notify(
        "success",
        res.settings.enabled
          ? `Daily summary schedule saved (${res.settings.send_local_time} ${res.settings.timezone}).`
          : "Daily summary disabled."
      );
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not save summary settings.");
    } finally {
      setSavingSummary(false);
    }
  };

  const handlePreviewSummary = async (deliver: boolean) => {
    if (deliver) setSendingSummary(true);
    else setPreviewingSummary(true);
    try {
      const res = await apiPost<{
        summary: {
          narrative: string;
          plane_count: number;
          local_date: string;
          push_status?: string;
          email_status?: string;
          email_error?: string;
        };
      }>("/api/v7/me/daily-summary/preview", { deliver });
      setPreviewResult(res.summary);
      if (deliver) {
        const pushSt = res.summary.push_status || "skipped";
        const emailSt = res.summary.email_status || "skipped";
        if (emailSt === "failed" || pushSt === "failed") {
          notify(
            "error",
            `Summary generated (${res.summary.plane_count} rare) · Push: ${pushSt}, Email: ${emailSt}${res.summary.email_error ? ` (${res.summary.email_error})` : ""}`
          );
        } else {
          notify("success", `Daily summary sent! Push: ${pushSt} · Email: ${emailSt}.`);
        }
        await loadAll();
      } else {
        notify("success", `Live preview ready (${res.summary.plane_count} rare plane(s)).`);
      }
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not generate summary.");
    } finally {
      if (deliver) setSendingSummary(false);
      else setPreviewingSummary(false);
    }
  };

  const handlePairNode = async (e: React.FormEvent) => {
    e.preventDefault();
    if (pairCode.trim().length !== 6) {
      notify("error", "Enter the 6-digit pairing code shown on your local Plane Alerts node.");
      return;
    }
    setPairingNode(true);
    try {
      await apiPost("/api/v7/nodes/pair", {
        pairing_code: pairCode.trim(),
        display_handle: pairHandle.trim() || undefined,
        region_label: pairRegion.trim() || undefined,
        public_opt_in: pairPublic,
      });
      setPairCode("");
      notify("success", "Local node paired! Zero port forwarding required.");
      await Promise.all([loadAll(), refresh()]);
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Pairing failed.");
    } finally {
      setPairingNode(false);
    }
  };

  const handleAddEmailProvider = async (e: React.FormEvent) => {
    e.preventDefault();
    setEmailSavedMsg("");
    const portNum = parseInt(smtpPort || "587", 10);
    if (smtpType === "custom_smtp" && (Number.isNaN(portNum) || portNum < 1 || portNum > 65535)) {
      notify("error", "SMTP port must be a valid number between 1 and 65535 (e.g. 587, 465, or 2525).");
      return;
    }
    if (!smtpName.trim() || !smtpFrom.trim() || !smtpSecret.trim()) {
      notify("error", "Label, From Email, and API Key / SMTP Password are required.");
      return;
    }
    if (smtpType === "custom_smtp" && !smtpHost.trim()) {
      notify("error", "SMTP Host is required for Custom SMTP.");
      return;
    }
    setSavingEmail(true);
    try {
      const config =
        smtpType === "custom_smtp"
          ? { host: smtpHost.trim(), port: portNum, username: smtpUser.trim(), starttls: portNum !== 465 }
          : {};
      const secrets = smtpType === "custom_smtp" ? { password: smtpSecret } : { api_key: smtpSecret };
      await apiPost("/api/v7/me/email-providers", {
        name: smtpName.trim(),
        provider_type: smtpType,
        from_email: smtpFrom.trim(),
        config,
        secrets,
        enabled: true,
      });
      setSmtpSecret("");
      setEmailSavedMsg(`Saved at ${formatSavedTime()}`);
      notify("success", "Custom email provider saved (AES-256-GCM encrypted in SQL).");
      await loadAll();
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not add email provider.");
    } finally {
      setSavingEmail(false);
    }
  };

  if (loading || !user) {
    return <div className="flex min-h-screen items-center justify-center bg-[#09090b] text-sm text-[#9aa3b8]">Loading flight deck...</div>;
  }

  const activeSubsCount = subs.filter((s) => Boolean(s.is_active)).length;
  const inputCls =
    "mt-1.5 w-full rounded-xl border border-[#272c3d] bg-[#09090b] px-3 py-2 text-sm text-[#f4f4f8] placeholder-[#607a99] focus:border-[#38bdf8] focus:outline-none";

  const navItems: { id: TabId; label: string; icon: React.ComponentType<{ className?: string }> }[] = [
    { id: "overview", label: "Flight Feed", icon: Compass03 },
    { id: "profiles", label: "Locations & Profiles", icon: MarkerPin01 },
    { id: "push", label: "Native Push & Telegram", icon: BellRinging01 },
    { id: "summary", label: "Rarity & Daily AI Summary", icon: Stars02 },
    { id: "nodes", label: "Local Nodes & Leaderboard", icon: Server01 },
    { id: "email", label: "Email & SMTP", icon: Mail01 },
  ];

  return (
    <div className="min-h-screen bg-[#09090b] text-[#f4f4f8]">
      {/* Top Bar */}
      <header className="sticky top-0 z-30 border-b border-[#232736] bg-[#09090b]/90 backdrop-blur-md">
        <div className="mx-auto flex max-w-7xl items-center justify-between gap-4 px-5 py-3.5 sm:px-8">
          <div className="flex min-w-0 items-center gap-2.5">
            <Link to="/" className="flex shrink-0 items-center gap-2 text-[#f4f4f8] no-underline">
              <span className="flex size-8 items-center justify-center rounded-lg border border-[#7c6cff] bg-[#151824]">
                <Plane className="size-4 text-[#38bdf8]" aria-hidden="true" />
              </span>
              <span className="whitespace-nowrap font-display text-base font-bold">Plane Alerts</span>
            </Link>
            <Badge tone="neutral" className="hidden sm:inline-flex">{user.username}</Badge>
          </div>

          <div className="flex shrink-0 items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              aria-label="Replay Setup Guide"
              onClick={() => {
                setOnboardingState({ step: "intro" });
                setOnboardingNeeded(true);
              }}
            >
              <Stars02 className="size-4 shrink-0 text-[#8b7cff]" aria-hidden="true" />
              <span className="hidden sm:inline">Setup Guide</span>
            </Button>
            <Button variant="secondary" size="sm" aria-label="Guide me through" onClick={() => setGuideOpen(true)}>
              <HelpCircle className="size-4 shrink-0 text-[#38bdf8]" aria-hidden="true" />
              <span className="hidden sm:inline">Guide me through</span>
            </Button>
            {user.role === "owner" || user.role === "admin" ? (
              <Link to="/admin-v7">
                <Button variant="secondary" size="sm">
                  <ShieldTick className="size-4 shrink-0 text-[#38bdf8]" aria-hidden="true" />
                  <span className="hidden xs:inline sm:inline">Admin</span>
                </Button>
              </Link>
            ) : null}
            <Button variant="ghost" size="sm" aria-label="Sign out" onClick={() => void logout()}>
              <LogOut01 className="size-4 shrink-0" aria-hidden="true" />
              <span className="hidden sm:inline">Sign out</span>
            </Button>
          </div>
        </div>
      </header>

      {/* Viewport-fixed toast feedback (always visible even when scrolled down) */}
      <ToastBanner toast={toast} onDismiss={() => setToast(null)} />

      <div className="mx-auto grid max-w-7xl gap-6 px-5 py-6 sm:px-8 lg:grid-cols-12">
        {/* Sidebar Navigation */}
        <aside className="min-w-0 lg:col-span-3">
          <nav className="pa-scroll-x flex flex-row gap-1.5 overflow-x-auto pb-2 lg:flex-col lg:pb-0">
            {navItems.map((item) => {
              const Icon = item.icon;
              const active = tab === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => switchTab(item.id)}
                  className={`flex shrink-0 items-center gap-2.5 rounded-xl px-3.5 py-2.5 text-sm font-medium transition-colors cursor-pointer ${
                    active
                      ? "bg-[#38bdf8]/15 text-[#f4f4f8] border border-[#38bdf8]/40"
                      : "text-[#9aa3b8] border border-transparent hover:bg-[#101a2d] hover:text-[#f4f4f8]"
                  }`}
                >
                  <Icon className={`size-4 ${active ? "text-[#38bdf8]" : ""}`} />
                  {item.label}
                </button>
              );
            })}
          </nav>

          {/* Always-accessible Push Help Card */}
          <Card className="mt-5 hidden border-[#203351] bg-[#11131a] lg:block">
            <div className="flex items-center gap-2 text-sm font-semibold text-[#f4f4f8]">
              <BellRinging01 className="size-4 text-[#38bdf8]" aria-hidden="true" />
              Native Mobile Push
            </div>
            <p className="mt-1.5 text-xs leading-relaxed text-[#9aa3b8]">
              {activeSubsCount > 0
                ? `${activeSubsCount} device(s) connected for direct lock-screen alerts.`
                : "Connect your iPhone or Android in 30 seconds — no Telegram app needed."}
            </p>
            <Button variant="secondary" size="sm" className="mt-3 w-full" onClick={() => setGuideOpen(true)}>
              Help — how do I do this?
            </Button>
          </Card>
        </aside>

        {/* Main Content Area */}
        <main className="min-w-0 space-y-6 lg:col-span-9">
          {tab === "overview" ? (
            <>
              <div className="grid grid-cols-2 gap-3.5 sm:grid-cols-4">
                <Card className="p-4">
                  <div className="text-xs text-[#8f98ad]">Connected Push Devices</div>
                  <div className="mt-1 font-mono text-2xl font-bold text-[#38bdf8]">{activeSubsCount}</div>
                </Card>
                <Card className="p-4">
                  <div className="text-xs text-[#8f98ad]">Active Profiles</div>
                  <div className="mt-1 font-mono text-2xl font-bold text-[#f4f4f8]">{profiles.length}</div>
                </Card>
                <Card className="p-4">
                  <div className="text-xs text-[#8f98ad]">Paired LAN Nodes</div>
                  <div className="mt-1 font-mono text-2xl font-bold text-[#f4f4f8]">{nodes.length}</div>
                </Card>
                <Card className="p-4">
                  <div className="text-xs text-[#8f98ad]">Daily Summary</div>
                  <div className="mt-1 font-mono text-lg font-bold text-[#f4f4f8]">
                    {summaryCfg?.enabled ? `${summaryCfg.send_local_time} Local` : "Off"}
                  </div>
                </Card>
              </div>

              {/* Next 60 Minutes — Planes Expected to Pass */}
              <Card data-pa-next60-card="true">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="font-display text-lg font-bold">Next 60 Minutes</h2>
                      <Badge tone="brand">{next60?.count ?? 0} expected</Badge>
                      {next60?.profile ? (
                        <Badge tone="neutral">{next60.profile.name} · {next60.profile.radius_km} km</Badge>
                      ) : null}
                    </div>
                    <p className="mt-0.5 text-xs text-[#9aa3b8]">
                      Live approaches, departures, inbound corridors, and learned route patterns expected to pass your horizon.
                    </p>
                  </div>
                  <Button variant="secondary" size="sm" disabled={next60Loading} onClick={() => void loadNext60()}>
                    <RefreshCw01 className={`size-3.5 ${next60Loading ? "animate-spin" : ""}`} aria-hidden="true" />
                    {next60Loading ? "Updating..." : "Refresh"}
                  </Button>
                </div>

                {/* Horizon filter pills */}
                <div className="mt-4 flex flex-wrap items-center gap-1.5">
                  {(
                    [
                      { id: "all", label: "All (0–60m)" },
                      { id: "0–15", label: "0–15 min" },
                      { id: "15–30", label: "15–30 min" },
                      { id: "30–60", label: "30–60 min" },
                    ] as const
                  ).map((b) => {
                    const count =
                      b.id === "all"
                        ? (next60?.rows || []).length
                        : (next60?.rows || []).filter((r) => r.bucket === b.id).length;
                    const active = next60Bucket === b.id;
                    return (
                      <button
                        key={b.id}
                        type="button"
                        onClick={() => setNext60Bucket(b.id)}
                        className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors cursor-pointer ${
                          active
                            ? "border-[#38bdf8]/50 bg-[#38bdf8]/15 text-[#f4f4f8]"
                            : "border-[#272c3d] bg-[#11131a] text-[#9aa3b8] hover:border-[#38bdf8]/30 hover:text-[#f4f4f8]"
                        }`}
                      >
                        <span>{b.label}</span>
                        <span className="font-mono text-[11px] opacity-80">{count}</span>
                      </button>
                    );
                  })}
                </div>

                {!next60?.profile ? (
                  <div className="mt-4 rounded-xl border border-dashed border-[#272c3d] p-6 text-center text-sm text-[#9aa3b8]">
                    Set a spotting location under <strong>Locations &amp; Profiles</strong> to see planes expected in the next 60 minutes.
                  </div>
                ) : (next60.rows || []).filter((r) => next60Bucket === "all" || r.bucket === next60Bucket).length === 0 ? (
                  <div className="mt-4 rounded-xl border border-dashed border-[#272c3d] p-6 text-center text-sm text-[#9aa3b8]">
                    No planes projected in this window right now. Live approaches and regional inbound flights appear automatically as they enter your corridor.
                  </div>
                ) : (
                  <div className="mt-4 space-y-2.5">
                    {(next60.rows || [])
                      .filter((r) => next60Bucket === "all" || r.bucket === next60Bucket)
                      .map((r) => {
                        const isLive = r.source === "live";
                        const dotCls = isLive
                          ? "bg-emerald-400"
                          : r.source === "route_oracle" || r.source === "departure" || r.source === "arrival"
                          ? "bg-[#38bdf8]"
                          : "bg-amber-400";
                        return (
                          <div
                            key={r.id}
                            data-pa-next60-row={r.callsign}
                            className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#232736] bg-[#0e1017] px-3.5 py-3 transition-colors hover:border-[#2e4870]"
                          >
                            <div className="flex min-w-0 items-center gap-3">
                              <div className="flex w-14 shrink-0 flex-col items-center justify-center rounded-lg border border-[#1f3354] bg-[#0f1d35] py-1.5 text-center">
                                <span className="font-mono text-sm font-bold text-[#38bdf8]">{r.minutes}m</span>
                                <span className="text-[10px] text-[#8f98ad] uppercase">{r.minutes > 30 ? "win" : "ETA"}</span>
                              </div>
                              <div className="min-w-0">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="font-mono font-semibold text-[#f4f4f8]">{r.callsign}</span>
                                  {r.aircraft_type && r.aircraft_type !== "Aircraft" ? (
                                    <Badge tone="neutral">{r.aircraft_type}</Badge>
                                  ) : null}
                                  <Badge tone={r.confidence === "High" ? "success" : r.confidence === "Medium" ? "brand" : "warning"}>
                                    {r.confidence}
                                  </Badge>
                                </div>
                                <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-[#8f98ad]">
                                  <span className="inline-flex items-center gap-1.5">
                                    <span className={`size-2 rounded-full ${dotCls}`} aria-hidden="true" />
                                    {isLive ? r.stage || "Live trajectory" : r.source_detail || r.source.replace(/_/g, " ")}
                                  </span>
                                  {r.closest_km !== null ? (
                                    <span className="font-mono text-[#bfd0e4]">· {r.closest_km.toFixed(1)} km CPA</span>
                                  ) : null}
                                  {r.altitude_ft !== null ? (
                                    <span className="font-mono text-[#bfd0e4]">· {r.altitude_ft.toLocaleString()} ft</span>
                                  ) : null}
                                </div>
                              </div>
                            </div>

                            <Button
                              variant="secondary"
                              size="sm"
                              aria-label={`Open plane info for ${r.callsign}`}
                              onClick={() =>
                                void openPlaneInfo({
                                  icao_hex: r.icao_hex,
                                  callsign: r.callsign,
                                  aircraft_type: r.aircraft_type,
                                  registration: r.registration,
                                  operator: r.operator,
                                  category: r.category,
                                  is_live: isLive,
                                  stage: r.stage || (isLive ? "live" : "forecast"),
                                  confidence: r.confidence,
                                  source: r.source,
                                  source_detail: r.source_detail,
                                  cpa_km: r.closest_km,
                                  eta_seconds: r.eta_seconds,
                                  altitude_ft: r.altitude_ft,
                                  ground_speed_kt: r.ground_speed_kt,
                                  heading_deg: r.heading_deg,
                                  predicted_cpa_at: r.predicted_cpa_at,
                                  links: r.links,
                                })
                              }
                            >
                              <InfoCircle className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
                              Plane Info
                            </Button>
                          </div>
                        );
                      })}
                  </div>
                )}
              </Card>

              <Card>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <h2 className="font-display text-lg font-bold">Recent Spotted Passes &amp; Rarity</h2>
                    <p className="text-xs text-[#9aa3b8]">Overhead passes scored against your personal rarity rules.</p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => setShowFullPassHistory((v) => !v)}
                    >
                      {showFullPassHistory ? "Live Feed (20m)" : "Full History"}
                    </Button>
                    <Button variant="secondary" size="sm" onClick={() => void loadAll()}>
                      <RefreshCw01 className="size-3.5" aria-hidden="true" />
                      Refresh
                    </Button>
                  </div>
                </div>

                {passes.length === 0 ? (
                  <div className="mt-6 rounded-xl border border-dashed border-[#272c3d] p-8 text-center text-sm text-[#9aa3b8]">
                    No passes recorded yet. Add your location under <strong>Locations &amp; Profiles</strong> or pair your local ADS-B node to start tracking overhead aircraft.
                  </div>
                ) : (
                  <div className="mt-4 space-y-2.5">
                    {passes.map((p) => (
                      <div
                        key={p.id}
                        data-pa-pass-row={p.callsign || p.icao_hex}
                        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#1a2940] bg-[#0e1017]/80 px-3.5 py-3 transition-colors hover:border-[#2c456b]"
                      >
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-mono font-semibold text-[#f4f4f8]">{p.callsign || p.icao_hex}</span>
                            <Badge tone="neutral">{p.aircraft_type || "UNK"}</Badge>
                            <Badge tone={p.rarity_score >= 75 ? "warning" : p.rarity_score >= 55 ? "brand" : "neutral"}>
                              Rarity {p.rarity_score}/100
                            </Badge>
                          </div>
                          <div className="mt-1 text-xs text-[#8f98ad]">
                            {(p.rarity_reasons || []).join(" · ") || p.category}
                          </div>
                        </div>
                        <div className="flex items-center gap-3">
                          <div className="text-right font-mono text-xs text-[#9aa3b8]">
                            {p.cpa_km !== null ? `${p.cpa_km.toFixed(1)} km CPA` : "—"}
                            {p.min_alt_ft !== null ? ` · ${p.min_alt_ft.toLocaleString()} ft` : ""}
                          </div>
                          <Button
                            variant="secondary"
                            size="sm"
                            aria-label={`Open plane info for ${p.callsign || p.icao_hex}`}
                            onClick={() =>
                              void openPlaneInfo({
                                pass_id: p.id,
                                icao_hex: p.icao_hex,
                                callsign: p.callsign || p.icao_hex,
                                aircraft_type: p.aircraft_type,
                                registration: p.registration,
                                operator: p.operator,
                                category: p.category,
                                cpa_km: p.cpa_km,
                                min_alt_ft: p.min_alt_ft,
                                altitude_ft: p.min_alt_ft,
                                max_elevation_deg: p.max_elevation_deg,
                                rarity_score: p.rarity_score,
                                rarity_reasons: p.rarity_reasons,
                                spotted_at_utc: p.spotted_at_utc,
                                stage: "spotted",
                                links: p.links,
                              })
                            }
                          >
                            <InfoCircle className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
                            Plane Info
                          </Button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </>
          ) : null}

          {tab === "profiles" ? (
            <div className="space-y-6">
              {/* Row 1: Location Selection & Saved Profiles */}
              <div className="grid gap-6 md:grid-cols-2">
                <Card>
                  <h2 className="font-display text-lg font-bold">Add Spotting Location Profile</h2>
                  <p className="mt-1 text-xs text-[#9aa3b8]">Create multiple locations (Home, Airport, Vacation) and switch anytime.</p>
                  <form onSubmit={handleCreateProfile} className="mt-4 space-y-3.5">
                    <div>
                      <label className="text-xs text-[#b9cde3]">Profile Name</label>
                      <input className={inputCls} required value={newProfName} onChange={(e) => setNewProfName(e.target.value)} />
                    </div>
                    <div className="grid grid-cols-2 gap-3">
                      <div>
                        <label className="text-xs text-[#b9cde3]">Latitude</label>
                        <input className={inputCls} required value={newProfLat} onChange={(e) => setNewProfLat(e.target.value)} />
                      </div>
                      <div>
                        <label className="text-xs text-[#b9cde3]">Longitude</label>
                        <input className={inputCls} required value={newProfLon} onChange={(e) => setNewProfLon(e.target.value)} />
                      </div>
                    </div>
                    <div>
                      <label className="text-xs text-[#b9cde3]">Alert Radius (km): {newProfRadius} km</label>
                      <input
                        type="range"
                        min="2"
                        max="150"
                        value={newProfRadius}
                        onChange={(e) => setNewProfRadius(e.target.value)}
                        className="mt-2 w-full cursor-pointer accent-[#38bdf8]"
                      />
                    </div>
                    <div className="flex flex-wrap gap-2">
                      <Button type="submit" disabled={savingProfile}>
                        <Plus className="size-4" aria-hidden="true" />
                        {savingProfile ? "Saving Profile..." : "Save & Activate Profile"}
                      </Button>
                      <button
                        type="button"
                        disabled={locatingGps}
                        onClick={() => {
                          if (!window.isSecureContext && window.location.hostname !== "localhost" && window.location.hostname !== "127.0.0.1") {
                            notify("error", "Browser GPS requires HTTPS (open via https://planealerts.xtenrore.com) or enter coordinates manually.");
                            return;
                          }
                          if (!navigator.geolocation) {
                            notify("error", "Geolocation is unavailable in this browser.");
                            return;
                          }
                          setLocatingGps(true);
                          navigator.geolocation.getCurrentPosition(
                            (pos) => {
                              setNewProfLat(pos.coords.latitude.toFixed(5));
                              setNewProfLon(pos.coords.longitude.toFixed(5));
                              setLocatingGps(false);
                              notify("success", "Coordinates updated from GPS.");
                            },
                            (err) => {
                              setLocatingGps(false);
                              if (err.code === 1) {
                                notify("error", "Location permission denied. Enable location access in your browser/site settings.");
                              } else if (err.code === 3) {
                                notify("error", "GPS timed out. Try again outdoors or enter coordinates manually.");
                              } else {
                                notify("error", "Could not read GPS position from this device.");
                              }
                            },
                            { enableHighAccuracy: true, timeout: 12000, maximumAge: 60000 }
                          );
                        }}
                        className="inline-flex h-10 items-center justify-center gap-2 rounded-lg border border-[#263a57] bg-[#142034] px-4 text-sm font-medium text-[#f4f4f8] transition-colors hover:bg-[#1b2b45] disabled:cursor-not-allowed disabled:opacity-50 cursor-pointer"
                      >
                        {locatingGps ? "Locating GPS..." : "Use My GPS"}
                      </button>
                    </div>
                  </form>
                </Card>

                <Card>
                  <h2 className="font-display text-lg font-bold">Saved Profiles</h2>
                  <p className="mt-1 text-xs text-[#9aa3b8]">Select a profile to customize which planes trigger alerts below.</p>
                  <div className="mt-4 space-y-3">
                    {profiles.length === 0 ? (
                      <p className="text-sm text-[#9aa3b8]">No profiles saved yet. Add your location on the left and configure your planes below.</p>
                    ) : (
                      profiles.map((p) => {
                        const cats = p.filter?.selected_categories || [];
                        const custom = p.filter?.custom_aircraft || [];
                        const isSelected = p.id === selectedProfileId;
                        const summaryLabel = cats.includes("All Aircraft")
                          ? "All Aircraft"
                          : [
                              ...cats.slice(0, 2),
                              cats.length > 2 ? `+${cats.length - 2} cats` : "",
                              custom.length > 0 ? `+${custom.length} custom` : "",
                            ]
                              .filter(Boolean)
                              .join(" · ") || "All Aircraft";
                        return (
                          <div
                            key={p.id}
                            className={`rounded-xl border p-3.5 transition-colors ${
                              isSelected
                                ? "border-[#38bdf8]/70 bg-[#161826]"
                                : "border-[#272c3d] bg-[#0d0f16]"
                            }`}
                          >
                            <div className="flex flex-wrap items-start justify-between gap-2">
                              <div>
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="font-semibold text-[#f4f4f8]">{p.name}</span>
                                  {p.is_active ? <Badge tone="success">Active</Badge> : null}
                                  {p.rules?.is_custom_profile ? <Badge tone="brand">Custom Profile</Badge> : null}
                                  {!p.notifications_enabled ? <Badge tone="warning">Muted</Badge> : null}
                                </div>
                                <div className="mt-0.5 font-mono text-xs text-[#8f98ad]">
                                  {p.latitude?.toFixed(4)}, {p.longitude?.toFixed(4)} · {p.radius_km} km
                                </div>
                                <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[#9aa3b8]">
                                  <Plane className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
                                  <span>{summaryLabel}</span>
                                  {p.min_alt_ft || p.max_alt_ft ? (
                                    <span className="font-mono text-[#7d98b6]">
                                      · {p.min_alt_ft ? `${p.min_alt_ft.toLocaleString()}ft` : "0"}–{p.max_alt_ft ? `${p.max_alt_ft.toLocaleString()}ft` : "∞"}
                                    </span>
                                  ) : null}
                                </div>
                              </div>
                              <div className="flex flex-wrap items-center gap-2">
                                <Button
                                  size="sm"
                                  variant={isSelected ? "primary" : "secondary"}
                                  onClick={() => {
                                    setConfirmDeleteProfileId(null);
                                    hydrateProfileFilter(p);
                                    planeFilterSectionRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
                                  }}
                                >
                                  <FilterLines className="size-3.5" aria-hidden="true" />
                                  Pick Planes
                                </Button>
                                {!p.is_active ? (
                                  <button
                                    type="button"
                                    disabled={activatingProfileId === p.id || deletingProfileId === p.id}
                                    onClick={async (e) => {
                                      e.stopPropagation();
                                      setConfirmDeleteProfileId(null);
                                      setActivatingProfileId(p.id);
                                      try {
                                        await apiPost(`/api/v7/me/profiles/${p.id}/activate`);
                                        notify("success", `Activated "${p.name}".`);
                                        await loadAll();
                                      } catch (err) {
                                        notify("error", err instanceof Error ? err.message : "Could not activate profile.");
                                      } finally {
                                        setActivatingProfileId(null);
                                      }
                                    }}
                                    className="inline-flex h-8 items-center justify-center rounded-lg border border-[#263a57] bg-[#142034] px-3 text-xs font-medium text-[#f4f4f8] transition-colors hover:bg-[#1b2b45] disabled:cursor-not-allowed disabled:opacity-45 cursor-pointer"
                                  >
                                    {activatingProfileId === p.id ? "Activating..." : "Activate"}
                                  </button>
                                ) : null}

                                {/* Isolated destructive action zone: never shares state or hitbox with Activate */}
                                <div className="ml-2 flex items-center gap-1.5 border-l border-[#1f314d] pl-3">
                                  {confirmDeleteProfileId === p.id ? (
                                    <>
                                      <button
                                        type="button"
                                        disabled={deletingProfileId === p.id}
                                        onClick={async (e) => {
                                          e.stopPropagation();
                                          setDeletingProfileId(p.id);
                                          try {
                                            await apiDelete(`/api/v7/me/profiles/${p.id}`);
                                            setConfirmDeleteProfileId(null);
                                            notify("success", `Profile "${p.name}" removed.`);
                                            await loadAll();
                                          } catch (err) {
                                            notify("error", err instanceof Error ? err.message : "Could not delete profile.");
                                          } finally {
                                            setDeletingProfileId(null);
                                          }
                                        }}
                                        className="inline-flex h-8 items-center justify-center rounded-lg border border-rose-500/60 bg-rose-950/90 px-2.5 text-xs font-semibold text-rose-200 hover:bg-rose-900 disabled:opacity-50 cursor-pointer"
                                      >
                                        {deletingProfileId === p.id ? "Deleting..." : "Confirm Delete"}
                                      </button>
                                      <button
                                        type="button"
                                        disabled={deletingProfileId === p.id}
                                        onClick={(e) => {
                                          e.stopPropagation();
                                          setConfirmDeleteProfileId(null);
                                        }}
                                        className="inline-flex h-8 items-center justify-center rounded-lg border border-[#263a57] bg-[#101a2d] px-2 text-xs text-[#9aa3b8] hover:text-[#f4f4f8] cursor-pointer"
                                      >
                                        Cancel
                                      </button>
                                    </>
                                  ) : (
                                    <button
                                      type="button"
                                      disabled={deletingProfileId === p.id || activatingProfileId === p.id}
                                      aria-label={`Delete profile ${p.name}`}
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        setConfirmDeleteProfileId(p.id);
                                      }}
                                      className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-rose-500/25 bg-rose-500/10 text-rose-400 transition-colors hover:border-rose-400/60 hover:bg-rose-500/20 disabled:cursor-not-allowed disabled:opacity-45 cursor-pointer"
                                    >
                                      <Trash01 className="size-4" aria-hidden="true" />
                                    </button>
                                  )}
                                </div>
                              </div>
                            </div>
                          </div>
                        );
                      })
                    )}
                  </div>
                </Card>
              </div>

              {/* Row 2: Aircraft Alert Selection directly below Location Selection */}
              <div ref={planeFilterSectionRef} id="profile-plane-alerts">
                <Card className="border-[#243958]">
                  <div className="flex flex-wrap items-start justify-between gap-4 border-b border-[#232736] pb-4">
                    <div>
                      <div className="flex flex-wrap items-center gap-2">
                        <FilterLines className="size-5 text-[#38bdf8]" aria-hidden="true" />
                        <h2 className="font-display text-lg font-bold">
                          Which Planes You Want Alerted
                        </h2>
                        {selectedProfileId ? (
                          <Badge tone="brand">
                            Profile: {profiles.find((p) => p.id === selectedProfileId)?.name || "Active"}
                          </Badge>
                        ) : (
                          <Badge tone="neutral">Applies to New Profile</Badge>
                        )}
                      </div>
                      <p className="mt-1 text-xs text-[#9aa3b8]">
                        Choose aircraft categories, specific ICAO type codes (like A388, B77W, A124, C17), excluded types, and altitude limits for this location profile.
                      </p>
                    </div>

                    {profiles.length > 1 ? (
                      <div className="min-w-[200px]">
                        <label className="text-[11px] font-medium text-[#8f98ad]">Editing Profile</label>
                        <select
                          value={selectedProfileId || ""}
                          onChange={(e) => {
                            const found = profiles.find((p) => p.id === e.target.value) || null;
                            hydrateProfileFilter(found);
                          }}
                          className="mt-1 w-full rounded-xl border border-[#272c3d] bg-[#09090b] px-3 py-1.5 text-xs text-[#f4f4f8] focus:border-[#38bdf8] focus:outline-none"
                        >
                          {profiles.map((p) => (
                            <option key={p.id} value={p.id}>
                              {p.name} {p.is_active ? "(Active)" : ""}
                            </option>
                          ))}
                        </select>
                      </div>
                    ) : null}
                  </div>

                  {/* Quick One-Click Spotter Presets */}
                  <div className="mt-4">
                    <div className="text-xs font-medium text-[#b9cde3]">Quick Presets</div>
                    <div className="mt-2 flex flex-wrap gap-2">
                      {PLANE_FILTER_PRESETS.map((preset) => {
                        const isMatch =
                          preset.categories.length === filterCategories.length &&
                          preset.categories.every((c) => filterCategories.includes(c));
                        return (
                          <button
                            key={preset.id}
                            type="button"
                            onClick={() => setFilterCategories(preset.categories)}
                            className={`rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors cursor-pointer ${
                              isMatch
                                ? "border-[#38bdf8] bg-[#38bdf8]/15 text-[#f4f4f8]"
                                : "border-[#223450] bg-[#0d0f16] text-[#9aa3b8] hover:border-[#38bdf8]/50 hover:text-[#f4f4f8]"
                            }`}
                          >
                            {preset.label}
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  {/* Aircraft Categories Grid */}
                  <div className="mt-5">
                    <div className="flex items-center justify-between">
                      <div className="text-xs font-medium text-[#b9cde3]">Aircraft Categories</div>
                      <span className="font-mono text-[11px] text-[#7d98b6]">
                        {filterCategories.includes("All Aircraft")
                          ? "Matching all aircraft types"
                          : `${filterCategories.length} categor${filterCategories.length === 1 ? "y" : "ies"} selected`}
                      </span>
                    </div>
                    <div className="mt-2.5 grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                      {categoryCatalog.map((cat) => {
                        const checked = filterCategories.includes(cat.name);
                        return (
                          <button
                            key={cat.name}
                            type="button"
                            onClick={() => toggleFilterCategory(cat.name)}
                            className={`flex flex-col items-start rounded-xl border p-3.5 text-left transition-colors cursor-pointer ${
                              checked
                                ? "border-[#38bdf8] bg-[#38bdf8]/12"
                                : "border-[#232736] bg-[#09090b] hover:border-[#2e486e]"
                            }`}
                          >
                            <div className="flex w-full items-center justify-between gap-2">
                              <span className="text-sm font-semibold text-[#f4f4f8]">{cat.name}</span>
                              <span
                                className={`flex size-5 shrink-0 items-center justify-center rounded-md border ${
                                  checked
                                    ? "border-[#38bdf8] bg-[#38bdf8] text-[#04131f]"
                                    : "border-[#2e4466] bg-[#0d172a]"
                                }`}
                              >
                                {checked ? <Check className="size-3.5" aria-hidden="true" /> : null}
                              </span>
                            </div>
                            {cat.description ? (
                              <p className="mt-1 text-[11px] leading-relaxed text-[#8f98ad]">
                                {cat.description}
                              </p>
                            ) : null}
                            {cat.sample_codes.length > 0 ? (
                              <div className="mt-2 flex flex-wrap gap-1">
                                {cat.sample_codes.map((code) => (
                                  <span
                                    key={code}
                                    className="rounded bg-[#111f36] px-1.5 py-0.5 font-mono text-[10px] text-[#9aa3b8]"
                                  >
                                    {code}
                                  </span>
                                ))}
                                {cat.total_codes > cat.sample_codes.length ? (
                                  <span className="px-1 font-mono text-[10px] text-[#6e87a6]">
                                    +{cat.total_codes - cat.sample_codes.length}
                                  </span>
                                ) : null}
                              </div>
                            ) : null}
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  {/* Custom Aircraft ICAO Codes + Excluded Aircraft Types */}
                  <div className="mt-6 grid gap-5 md:grid-cols-2">
                    <div className="rounded-xl border border-[#232736] bg-[#09090b] p-4">
                      <div className="text-xs font-semibold text-[#f4f4f8]">Custom Aircraft Types (ICAO Codes)</div>
                      <p className="mt-0.5 text-[11px] text-[#8f98ad]">
                        Always alert on specific aircraft models (families expand automatically, e.g. B744 catches 747s).
                      </p>
                      <div className="mt-2.5 flex gap-2">
                        <input
                          value={customIcaoDraft}
                          onChange={(e) => setCustomIcaoDraft(e.target.value.toUpperCase())}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              addCustomIcaos(customIcaoDraft);
                            }
                          }}
                          placeholder="e.g. A388, B77W, A124, C17"
                          className="w-full rounded-xl border border-[#272c3d] bg-[#0d172a] px-3 py-1.5 font-mono text-xs text-[#f4f4f8] placeholder-[#607a99] focus:border-[#38bdf8] focus:outline-none"
                        />
                        <Button size="sm" variant="secondary" onClick={() => addCustomIcaos(customIcaoDraft)}>
                          Add
                        </Button>
                      </div>
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        {POPULAR_CUSTOM_ICAOS.filter((c) => !filterCustomTypes.includes(c)).map((code) => (
                          <button
                            key={code}
                            type="button"
                            onClick={() => addCustomIcaos(code)}
                            className="rounded-md border border-[#223450] bg-[#0e1a2f] px-2 py-0.5 font-mono text-[11px] text-[#9aa3b8] hover:border-[#38bdf8] hover:text-[#f4f4f8] cursor-pointer"
                          >
                            + {code}
                          </button>
                        ))}
                      </div>
                      {filterCustomTypes.length > 0 ? (
                        <div className="mt-3 flex flex-wrap gap-1.5">
                          {filterCustomTypes.map((code) => (
                            <span
                              key={code}
                              className="inline-flex items-center gap-1 rounded-full border border-[#38bdf8]/40 bg-[#38bdf8]/15 px-2.5 py-0.5 font-mono text-xs text-[#7dd3fc]"
                            >
                              {code}
                              <button
                                type="button"
                                aria-label={`Remove ${code}`}
                                onClick={() => setFilterCustomTypes((prev) => prev.filter((c) => c !== code))}
                                className="hover:text-white cursor-pointer"
                              >
                                <XClose className="size-3" aria-hidden="true" />
                              </button>
                            </span>
                          ))}
                        </div>
                      ) : null}
                    </div>

                    <div className="rounded-xl border border-[#232736] bg-[#09090b] p-4">
                      <div className="text-xs font-semibold text-[#f4f4f8]">Excluded / Muted Aircraft Types</div>
                      <p className="mt-0.5 text-[11px] text-[#8f98ad]">
                        Never alert on these ICAO codes even if All Aircraft or their category is selected.
                      </p>
                      <div className="mt-2.5 flex gap-2">
                        <input
                          value={disabledIcaoDraft}
                          onChange={(e) => setDisabledIcaoDraft(e.target.value.toUpperCase())}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              addDisabledIcaos(disabledIcaoDraft);
                            }
                          }}
                          placeholder="e.g. B738, A320, C172"
                          className="w-full rounded-xl border border-[#272c3d] bg-[#0d172a] px-3 py-1.5 font-mono text-xs text-[#f4f4f8] placeholder-[#607a99] focus:border-[#38bdf8] focus:outline-none"
                        />
                        <Button size="sm" variant="secondary" onClick={() => addDisabledIcaos(disabledIcaoDraft)}>
                          Mute
                        </Button>
                      </div>
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        {COMMON_EXCLUDED_ICAOS.filter((c) => !filterDisabledTypes.includes(c)).map((code) => (
                          <button
                            key={code}
                            type="button"
                            onClick={() => addDisabledIcaos(code)}
                            className="rounded-md border border-[#223450] bg-[#0e1a2f] px-2 py-0.5 font-mono text-[11px] text-[#9aa3b8] hover:border-rose-400/60 hover:text-rose-200 cursor-pointer"
                          >
                            - {code}
                          </button>
                        ))}
                      </div>
                      {filterDisabledTypes.length > 0 ? (
                        <div className="mt-3 flex flex-wrap gap-1.5">
                          {filterDisabledTypes.map((code) => (
                            <span
                              key={code}
                              className="inline-flex items-center gap-1 rounded-full border border-rose-500/40 bg-rose-500/15 px-2.5 py-0.5 font-mono text-xs text-rose-200"
                            >
                              {code}
                              <button
                                type="button"
                                aria-label={`Unmute ${code}`}
                                onClick={() => setFilterDisabledTypes((prev) => prev.filter((c) => c !== code))}
                                className="hover:text-white cursor-pointer"
                              >
                                <XClose className="size-3" aria-hidden="true" />
                              </button>
                            </span>
                          ))}
                        </div>
                      ) : null}
                    </div>
                  </div>

                  {/* Optional Altitude & Elevation Bounds + Notifications Toggle */}
                  <div className="mt-5 grid gap-4 sm:grid-cols-3">
                    <div>
                      <label className="text-xs text-[#b9cde3]">Min Altitude (ft, optional)</label>
                      <input
                        type="number"
                        min={0}
                        max={65000}
                        placeholder="No minimum"
                        value={filterMinAlt}
                        onChange={(e) => setFilterMinAlt(e.target.value)}
                        className={inputCls}
                      />
                    </div>
                    <div>
                      <label className="text-xs text-[#b9cde3]">Max Altitude (ft, optional)</label>
                      <input
                        type="number"
                        min={0}
                        max={65000}
                        placeholder="e.g. 25000"
                        value={filterMaxAlt}
                        onChange={(e) => setFilterMaxAlt(e.target.value)}
                        className={inputCls}
                      />
                    </div>
                    <div>
                      <label className="text-xs text-[#b9cde3]">Min Sky Elevation (°, optional)</label>
                      <input
                        type="number"
                        min={0}
                        max={90}
                        step="1"
                        placeholder="e.g. 15"
                        value={filterMinElev}
                        onChange={(e) => setFilterMinElev(e.target.value)}
                        className={inputCls}
                      />
                    </div>
                  </div>

                  {/* Airline-on-Plane Exclusions & Poor Weather/Nighttime Conditions Toggle */}
                  <AirlineAndConditionsPanel
                    excludedAirlines={filterExcludedAirlines}
                    excludedByType={filterExcludedByType}
                    poorConditionsMode={filterPoorConditionsMode}
                    onChangeExcludedAirlines={setFilterExcludedAirlines}
                    onChangeExcludedByType={setFilterExcludedByType}
                    onChangePoorConditionsMode={setFilterPoorConditionsMode}
                  />

                  <div className="mt-5 flex flex-wrap items-center justify-between gap-4 border-t border-[#232736] pt-4">
                    <ToggleSwitch
                      checked={filterAlertsEnabled}
                      label="Live Alerts Enabled for This Profile"
                      description="Pause alerts for this profile anytime without deleting your filter."
                      onChange={setFilterAlertsEnabled}
                    />
                    <div className="flex flex-wrap items-center gap-3">
                      <Button
                        onClick={() => void handleSavePlaneFilter()}
                        disabled={savingPlaneFilter || profiles.length === 0}
                      >
                        <CheckCircle className="size-4" aria-hidden="true" />
                        {savingPlaneFilter
                          ? "Saving..."
                          : selectedProfileId
                            ? `Save Plane Alerts for "${profiles.find((p) => p.id === selectedProfileId)?.name || "Profile"}"`
                            : "Create a Location Profile Above First"}
                      </Button>
                      {planeFilterSavedMsg ? (
                        <span className="inline-flex items-center gap-1.5 text-xs font-medium text-emerald-300">
                          <CheckCircle className="size-3.5" aria-hidden="true" />
                          {planeFilterSavedMsg}
                        </span>
                      ) : null}
                    </div>
                  </div>
                </Card>
              </div>

              {/* Row 3: Live Location & Smart r = 15 km Radius Tracking */}
              <SmartLocationCard
                activeProfile={profiles.find((p) => p.is_active) || profiles[0] || null}
                onRefresh={loadAll}
                onNotify={notify}
              />

              {/* Row 4: Bottom-Bar AI Natural-Language Profile Builder */}
              <AiProfileBuilderBar onApplied={loadAll} onNotify={notify} />
            </div>
          ) : null}

          {tab === "push" ? (
            <div className="space-y-6">
              <Card>
                <div className="flex flex-wrap items-start justify-between gap-4">
                  <div>
                    <h2 className="font-display text-lg font-bold">Native Push Notifications (iPhone, Android &amp; Desktop)</h2>
                    <p className="mt-1 text-xs text-[#9aa3b8]">
                      Direct RFC 8291/8292 encrypted push straight to your devices with zero Telegram dependency.
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    <Button variant="secondary" onClick={() => setGuideOpen(true)}>
                      <HelpCircle className="size-4 text-[#38bdf8]" aria-hidden="true" />
                      Help — how do I do this?
                    </Button>
                    <Button onClick={() => void handleEnablePush()} disabled={enablingPush}>
                      <BellRinging01 className="size-4" aria-hidden="true" />
                      {enablingPush ? "Connecting..." : "Enable on This Device"}
                    </Button>
                    <Button variant="secondary" onClick={() => void handleTestPush()} disabled={testingPush || activeSubsCount === 0}>
                      <Send01 className="size-4" aria-hidden="true" />
                      Send Test Push
                    </Button>
                  </div>
                </div>

                <div className="mt-5 space-y-2.5">
                  {subs.length === 0 ? (
                    <div className="rounded-xl border border-dashed border-[#272c3d] p-6 text-center text-sm text-[#9aa3b8]">
                      No devices connected yet. Click <strong>Help — how do I do this?</strong> to pick Safari, Chrome, Google, or Desktop and connect in 30 seconds.
                    </div>
                  ) : (
                    subs.map((s) => (
                      <div key={s.id} className="flex items-center justify-between gap-3 rounded-xl border border-[#272c3d] bg-[#0d0f16] px-4 py-3">
                        <div>
                          <div className="flex items-center gap-2">
                            <span className="text-sm font-semibold text-[#f4f4f8]">{s.device_label}</span>
                            <Badge tone={s.is_active ? "success" : "danger"}>{s.is_active ? "Connected" : "Expired"}</Badge>
                            <Badge tone="neutral">{s.platform}</Badge>
                          </div>
                          <div className="mt-0.5 text-xs text-[#8f98ad]">
                            {s.browser} {s.last_push_at ? `· Last push: ${s.last_push_at}` : "· Ready for first alert"}
                          </div>
                        </div>
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={busyRowId === s.id}
                          aria-label={`Disconnect ${s.device_label}`}
                          onClick={async () => {
                            setBusyRowId(s.id);
                            try {
                              await apiDelete(`/api/v7/push/subscriptions/${s.id}`);
                              notify("success", "Device disconnected.");
                              await Promise.all([loadAll(), refresh()]);
                            } catch (err) {
                              notify("error", err instanceof Error ? err.message : "Could not disconnect device.");
                            } finally {
                              setBusyRowId(null);
                            }
                          }}
                        >
                          <Trash01 className="size-4 text-rose-400" aria-hidden="true" />
                        </Button>
                      </div>
                    ))
                  )}
                </div>
              </Card>

              <Card>
                <div className="flex items-center justify-between">
                  <div>
                    <div className="flex items-center gap-2">
                      <h3 className="font-display text-base font-bold">Legacy Channel — Telegram Bot</h3>
                      <Badge tone="neutral">Legacy · Opt-In</Badge>
                    </div>
                    <p className="mt-1 text-xs text-[#9aa3b8]">
                      Off by default in v7.0. If your account is linked to @PlaneSpotterXYZBot, you can optionally mirror alerts there.
                    </p>
                  </div>
                </div>
                <div className="mt-4">
                  {legacyTg.linked ? (
                    <ToggleSwitch
                      checked={legacyTg.enabled}
                      label={`Mirror alerts to Legacy Telegram (@${legacyTg.link?.telegram_username || legacyTg.link?.telegram_user_id})`}
                      description="Native Web Push always stays your primary alert delivery channel."
                      onChange={async (next) => {
                        try {
                          await apiPatch("/api/v7/push/legacy-telegram", { enabled: next });
                          setLegacyTg((cur) => ({ ...cur, enabled: next }));
                          notify("success", next ? "Legacy Telegram mirroring enabled." : "Legacy Telegram disabled.");
                        } catch (err) {
                          notify("error", err instanceof Error ? err.message : "Could not update Legacy Telegram setting.");
                        }
                      }}
                    />
                  ) : (
                    <div className="rounded-xl border border-[#1d2d47] bg-[#0d0f16] px-4 py-3 text-xs text-[#9aa3b8]">
                      No Legacy Telegram account linked. An admin can link an existing Telegram user ID to import your v6 profiles anytime.
                    </div>
                  )}
                </div>
              </Card>
            </div>
          ) : null}

          {tab === "summary" ? (
            !summaryCfg || !rarity ? (
              <Card>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <h2 className="font-display text-lg font-bold">
                      {dataLoading ? "Loading Rarity & Daily AI Summary..." : "Could not load summary settings"}
                    </h2>
                    <p className="mt-1 text-xs text-[#9aa3b8]">
                      {dataError || "Fetching your personal rarity thresholds and daily briefing schedule."}
                    </p>
                  </div>
                  {!dataLoading ? (
                    <Button variant="secondary" size="sm" onClick={() => void loadAll()}>
                      <RefreshCw01 className="size-3.5" aria-hidden="true" />
                      Retry
                    </Button>
                  ) : null}
                </div>
              </Card>
            ) : (
            <div className="space-y-6">
              <Card>
                <ToggleSwitch
                  checked={summaryCfg.enabled}
                  disabled={savingSummary}
                  label="Enable Daily AI Summary of Rarest Planes"
                  description="Receive a daily AI-written briefing showing when the rarest planes passed your location."
                  onChange={(next) => void handleUpdateSummary({ enabled: next })}
                />

                {summaryCfg.enabled ? (
                  <div className="mt-5 grid gap-4 border-t border-[#1d2d47] pt-5 sm:grid-cols-2">
                    <div>
                      <label className="flex items-center gap-1.5 text-xs font-medium text-[#b9cde3]">
                        <Clock className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
                        Daily Send Time (Your Local Time)
                      </label>
                      <input
                        type="time"
                        className={inputCls}
                        value={(summaryCfg.send_local_time || "08:00").slice(0, 5)}
                        onChange={(e) => setSummaryCfg({ ...summaryCfg, send_local_time: e.target.value.slice(0, 5) })}
                      />
                    </div>
                    <div>
                      <div className="flex items-center justify-between gap-2">
                        <label className="text-xs font-medium text-[#b9cde3]">IANA Timezone (DST-Safe)</label>
                        <button
                          type="button"
                          onClick={() => {
                            const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
                            setSummaryCfg({ ...summaryCfg, timezone: tz });
                            notify("success", `Detected browser timezone: ${tz}. Click Save Daily Schedule to persist.`);
                          }}
                          className="text-[11px] font-medium text-[#38bdf8] hover:underline cursor-pointer"
                        >
                          Use Browser TZ
                        </button>
                      </div>
                      <input
                        list="pa-iana-timezones"
                        className={inputCls}
                        value={summaryCfg.timezone}
                        onChange={(e) => setSummaryCfg({ ...summaryCfg, timezone: e.target.value })}
                        placeholder="Europe/Istanbul"
                      />
                      <datalist id="pa-iana-timezones">
                        {COMMON_IANA_TIMEZONES.map((tz) => (
                          <option key={tz} value={tz} />
                        ))}
                      </datalist>
                    </div>
                    <ToggleSwitch
                      checked={summaryCfg.deliver_push}
                      label="Deliver via Native Push Notification"
                      onChange={(v) => setSummaryCfg({ ...summaryCfg, deliver_push: v })}
                    />
                    <ToggleSwitch
                      checked={summaryCfg.deliver_email}
                      label="Deliver via Email Summary"
                      onChange={(v) => setSummaryCfg({ ...summaryCfg, deliver_email: v })}
                    />
                    <ToggleSwitch
                      checked={summaryCfg.include_ai_narrative}
                      label="AI-Generated Spotting Briefing"
                      description="Uses our free multi-provider AI pool with automatic template fallback."
                      onChange={(v) => setSummaryCfg({ ...summaryCfg, include_ai_narrative: v })}
                    />
                    <div>
                      <label className="text-xs font-medium text-[#b9cde3]">Max Rare Planes Included ({summaryCfg.max_planes})</label>
                      <input
                        type="range"
                        min="1"
                        max="20"
                        value={summaryCfg.max_planes}
                        onChange={(e) => setSummaryCfg({ ...summaryCfg, max_planes: parseInt(e.target.value, 10) })}
                        className="mt-2 w-full cursor-pointer accent-[#38bdf8]"
                      />
                    </div>
                    <div className="flex flex-wrap items-center gap-2.5 sm:col-span-2">
                      <Button disabled={savingSummary} onClick={() => void handleUpdateSummary(summaryCfg)}>
                        <CheckCircle className="size-4" aria-hidden="true" />
                        {savingSummary ? "Saving Schedule..." : "Save Daily Schedule"}
                      </Button>
                      <Button variant="secondary" disabled={previewingSummary || sendingSummary} onClick={() => void handlePreviewSummary(false)}>
                        {previewingSummary ? "Generating Preview..." : "Preview Summary Now"}
                      </Button>
                      <Button variant="secondary" disabled={sendingSummary || previewingSummary} onClick={() => void handlePreviewSummary(true)}>
                        <Send01 className="size-4" aria-hidden="true" />
                        {sendingSummary ? "Sending..." : "Send Now"}
                      </Button>
                      {summarySavedMsg ? (
                        <span data-pa-inline-saved="summary" className="inline-flex items-center gap-1.5 text-xs font-medium text-emerald-300">
                          <CheckCircle className="size-3.5" aria-hidden="true" />
                          {summarySavedMsg}
                        </span>
                      ) : null}
                    </div>
                  </div>
                ) : (
                  <p className="mt-3 text-xs text-[#8f98ad]">
                    Toggle this switch on to configure your local send time, timezone, and push/email channels.
                  </p>
                )}

                {previewResult ? (
                  <div className="mt-4 rounded-xl border border-[#38bdf8]/35 bg-[#0c1a30] p-4">
                    <div className="font-mono text-xs uppercase text-[#38bdf8]">
                      Live Preview ({previewResult.local_date} · {previewResult.plane_count} rare plane(s))
                    </div>
                    <p className="mt-1.5 text-sm leading-relaxed text-[#f4f4f8]">{previewResult.narrative}</p>
                  </div>
                ) : null}
              </Card>

              <Card>
                <h2 className="font-display text-lg font-bold">Per-User Rarity Rules</h2>
                <p className="mt-1 text-xs text-[#9aa3b8]">Decide exactly which aircraft count as rare for your daily summary.</p>
                <div className="mt-4 grid gap-4 sm:grid-cols-2">
                  <div>
                    <label className="text-xs font-medium text-[#b9cde3]">Rarity Preset</label>
                    <select
                      className={inputCls}
                      value={rarity.preset}
                      onChange={(e) => setRarity({ ...rarity, preset: e.target.value })}
                    >
                      <option value="rare_and_first_time">Rare + First-Time Local Visitors</option>
                      <option value="ultra_rare">Ultra-Rare Only (Score 75+)</option>
                      <option value="military_heavy">Military, Gov &amp; Heavy Cargo</option>
                      <option value="custom">Custom Threshold &amp; Pins</option>
                    </select>
                  </div>
                  <div>
                    <label className="text-xs font-medium text-[#b9cde3]">
                      Minimum Rarity Score: <span className="font-mono text-[#38bdf8]">{rarity.min_rarity_score}/100</span>
                    </label>
                    <input
                      type="range"
                      min="20"
                      max="95"
                      value={rarity.min_rarity_score}
                      onChange={(e) => setRarity({ ...rarity, min_rarity_score: parseInt(e.target.value, 10) })}
                      className="mt-2.5 w-full cursor-pointer accent-[#38bdf8]"
                    />
                  </div>
                  <div>
                    <label className="text-xs font-medium text-[#b9cde3]">Always Rare ICAO Types (comma-separated)</label>
                    <input
                      className={inputCls}
                      value={alwaysRareInput}
                      onChange={(e) => setAlwaysRareInput(e.target.value)}
                      placeholder="A124, B748, C17, A388"
                    />
                  </div>
                  <div>
                    <label className="text-xs font-medium text-[#b9cde3]">Ignore Common Types (comma-separated)</label>
                    <input
                      className={inputCls}
                      value={ignoreInput}
                      onChange={(e) => setIgnoreInput(e.target.value)}
                      placeholder="A320, B738, A21N"
                    />
                  </div>
                  <div>
                    <label className="text-xs font-medium text-[#b9cde3]">
                      First-Time Visitor Lookback Window: <span className="font-mono text-[#38bdf8]">{rarity.novelty_window_days} days</span>
                    </label>
                    <input
                      type="range"
                      min="7"
                      max="180"
                      value={rarity.novelty_window_days || 30}
                      onChange={(e) => setRarity({ ...rarity, novelty_window_days: parseInt(e.target.value, 10) })}
                      className="mt-2.5 w-full cursor-pointer accent-[#38bdf8]"
                    />
                  </div>
                  <div className="sm:col-span-2">
                    <div className="mb-2 text-xs font-medium text-[#b9cde3]">Boosted Categories</div>
                    <div className="flex flex-wrap gap-2">
                      {availableCategories.map((cat) => {
                        const selected = rarity.categories.includes(cat);
                        return (
                          <button
                            key={cat}
                            type="button"
                            onClick={() =>
                              setRarity({
                                ...rarity,
                                categories: selected
                                  ? rarity.categories.filter((c) => c !== cat)
                                  : [...rarity.categories, cat],
                              })
                            }
                            className={`rounded-full border px-3 py-1 text-xs font-medium cursor-pointer ${
                              selected
                                ? "border-[#38bdf8] bg-[#38bdf8]/15 text-[#f4f4f8]"
                                : "border-[#233654] bg-[#0b1324] text-[#9aa3b8]"
                            }`}
                          >
                            {cat}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-3 sm:col-span-2">
                    <Button disabled={savingRarity} onClick={() => void handleSaveRarity(rarity)}>
                      <CheckCircle className="size-4" aria-hidden="true" />
                      {savingRarity ? "Saving Rules..." : "Save Rarity Rules"}
                    </Button>
                    {raritySavedMsg ? (
                      <span data-pa-inline-saved="rarity" className="inline-flex items-center gap-1.5 text-xs font-medium text-emerald-300">
                        <CheckCircle className="size-3.5" aria-hidden="true" />
                        {raritySavedMsg}
                      </span>
                    ) : null}
                  </div>
                </div>
              </Card>

              <Card>
                <h3 className="font-display text-base font-bold">Past Daily Summaries</h3>
                <div className="mt-3 space-y-3">
                  {summaryHistory.length === 0 ? (
                    <p className="text-xs text-[#9aa3b8]">No daily summaries generated yet.</p>
                  ) : (
                    summaryHistory.map((item) => (
                      <div key={item.id} className="rounded-xl border border-[#1d2d47] bg-[#0d0f16] p-4">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="font-mono text-sm font-semibold text-[#38bdf8]">{item.local_date}</span>
                          <div className="flex gap-1.5">
                            <Badge tone="neutral">{item.plane_count} rare</Badge>
                            <Badge tone={item.push_status === "sent" ? "success" : "neutral"}>Push: {item.push_status}</Badge>
                            <Badge tone={item.email_status === "sent" ? "success" : "neutral"}>Email: {item.email_status}</Badge>
                          </div>
                        </div>
                        <p className="mt-2 text-sm text-[#d4e1f0]">{item.ai_narrative}</p>
                      </div>
                    ))
                  )}
                </div>
              </Card>
            </div>
            )
          ) : null}

          {tab === "nodes" ? (
            <div className="space-y-6">
              <Card>
                <h2 className="font-display text-lg font-bold">Pair a Local Raspberry Pi / LAN Node (Zero Port Forwarding)</h2>
                <p className="mt-1 text-xs text-[#9aa3b8]">
                  Enter the 6-digit pairing code shown on your local Plane Alerts v7 installer. Your home node opens an encrypted outbound WebSocket — zero router ports required.
                </p>
                <form onSubmit={handlePairNode} className="mt-4 grid gap-3 sm:grid-cols-2">
                  <div>
                    <label className="text-xs text-[#b9cde3]">6-Digit Pairing Code</label>
                    <input
                      className={`${inputCls} font-mono text-base tracking-[0.3em]`}
                      maxLength={6}
                      required
                      value={pairCode}
                      onChange={(e) => setPairCode(e.target.value.replace(/\D/g, "").slice(0, 6))}
                      placeholder="123456"
                    />
                  </div>
                  <div>
                    <label className="text-xs text-[#b9cde3]">Public Leaderboard Handle</label>
                    <input className={inputCls} value={pairHandle} onChange={(e) => setPairHandle(e.target.value)} placeholder={`@${user.username}`} />
                  </div>
                  <div>
                    <label className="text-xs text-[#b9cde3]">Coarse Region Label (never exact GPS)</label>
                    <input className={inputCls} value={pairRegion} onChange={(e) => setPairRegion(e.target.value)} placeholder="Istanbul, TR" />
                  </div>
                  <div className="flex items-end pb-1">
                    <ToggleSwitch checked={pairPublic} onChange={setPairPublic} label="Show on Public Leaderboard" />
                  </div>
                  <div className="sm:col-span-2">
                    <Button type="submit" disabled={pairingNode || pairCode.length !== 6}>
                      <Server01 className="size-4" aria-hidden="true" />
                      {pairingNode ? "Pairing Node..." : "Pair Local Node"}
                    </Button>
                  </div>
                </form>
              </Card>

              <Card>
                <div className="flex items-center justify-between">
                  <h3 className="font-display text-base font-bold">Your Paired Nodes</h3>
                  <Link to="/#leaderboard" className="inline-flex items-center gap-1 text-xs text-[#38bdf8] hover:underline">
                    <Trophy01 className="size-3.5" aria-hidden="true" />
                    View Leaderboard
                  </Link>
                </div>
                <div className="mt-4 space-y-3">
                  {nodes.length === 0 ? (
                    <p className="text-sm text-[#9aa3b8]">No paired nodes yet.</p>
                  ) : (
                    nodes.map((n) => (
                      <div key={n.id} className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#1d2e49] bg-[#0d0f16] p-4">
                        <div>
                          <div className="flex items-center gap-2">
                            <span className={`size-2 rounded-full ${n.is_online ? "bg-emerald-400" : "bg-slate-600"}`} />
                            <span className="font-semibold text-[#f4f4f8]">{n.node_name}</span>
                            <Badge tone="brand">Score {n.score}</Badge>
                            <Badge tone={n.public_opt_in ? "success" : "neutral"}>
                              {n.public_opt_in ? "Leaderboard ON" : "Private"}
                            </Badge>
                          </div>
                          <div className="mt-1 text-xs text-[#8f98ad]">
                            {n.display_handle} · {n.region_label || "Global"} · {n.total_passes_detected} passes ({n.total_rare_passes} rare)
                          </div>
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={busyRowId === n.id}
                            onClick={async () => {
                              setBusyRowId(n.id);
                              try {
                                await apiPatch(`/api/v7/nodes/${n.id}`, { public_opt_in: !n.public_opt_in });
                                notify("success", n.public_opt_in ? "Node hidden from public leaderboard." : "Node added to public leaderboard.");
                                await loadAll();
                              } catch (err) {
                                notify("error", err instanceof Error ? err.message : "Could not update leaderboard visibility.");
                              } finally {
                                setBusyRowId(null);
                              }
                            }}
                          >
                            {n.public_opt_in ? "Hide from Board" : "Join Board"}
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={busyRowId === n.id}
                            aria-label={`Unpair node ${n.node_name}`}
                            onClick={async () => {
                              setBusyRowId(n.id);
                              try {
                                await apiDelete(`/api/v7/nodes/${n.id}`);
                                notify("success", `Node "${n.node_name}" unpaired.`);
                                await Promise.all([loadAll(), refresh()]);
                              } catch (err) {
                                notify("error", err instanceof Error ? err.message : "Could not unpair node.");
                              } finally {
                                setBusyRowId(null);
                              }
                            }}
                          >
                            <Trash01 className="size-4 text-rose-400" aria-hidden="true" />
                          </Button>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </Card>
            </div>
          ) : null}

          {tab === "email" ? (
            <div className="space-y-6">
              <Card>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <h2 className="font-display text-lg font-bold">Email &amp; SMTP Delivery Mode</h2>
                    <p className="mt-1 text-xs text-[#9aa3b8]">
                      Default hosted delivery uses <code className="font-mono text-[#38bdf8]">{hostedFrom}</code> for free. Self-hosters or power users can plug in their own SMTP (587/465/2525) or Resend/Brevo key below.
                    </p>
                  </div>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={testingEmail}
                    onClick={async () => {
                      setTestingEmail(true);
                      try {
                        const r = await apiPost<{ ok: boolean; provider_type: string; error?: string }>("/api/v7/me/email-providers/test");
                        if (r.ok) notify("success", `Test email sent via ${r.provider_type}!`);
                        else notify("error", r.error || "Test email failed.");
                      } catch (err) {
                        notify("error", err instanceof Error ? err.message : "Test email failed.");
                      } finally {
                        setTestingEmail(false);
                      }
                    }}
                  >
                    <Send01 className="size-4" aria-hidden="true" />
                    {testingEmail ? "Sending Test..." : "Send Test Email"}
                  </Button>
                </div>

                <form onSubmit={handleAddEmailProvider} className="mt-5 grid gap-3 border-t border-[#1d2d47] pt-5 sm:grid-cols-2">
                  <div>
                    <label className="text-xs text-[#b9cde3]">Provider Type</label>
                    <select className={inputCls} value={smtpType} onChange={(e) => setSmtpType(e.target.value as "custom_smtp" | "resend" | "brevo")}>
                      <option value="custom_smtp">Own Custom SMTP (587 / 465 / 2525)</option>
                      <option value="resend">Own Resend API Key</option>
                      <option value="brevo">Own Brevo API Key</option>
                    </select>
                  </div>
                  <div>
                    <label className="text-xs text-[#b9cde3]">Label</label>
                    <input className={inputCls} required value={smtpName} onChange={(e) => setSmtpName(e.target.value)} />
                  </div>
                  <div>
                    <label className="text-xs text-[#b9cde3]">From Email</label>
                    <input className={inputCls} type="email" required value={smtpFrom} onChange={(e) => setSmtpFrom(e.target.value)} placeholder="alerts@yourdomain.com" />
                  </div>
                  {smtpType === "custom_smtp" ? (
                    <>
                      <div>
                        <label className="text-xs text-[#b9cde3]">SMTP Host</label>
                        <input className={inputCls} required value={smtpHost} onChange={(e) => setSmtpHost(e.target.value)} placeholder="smtp.gmail.com" />
                      </div>
                      <div>
                        <label className="text-xs text-[#b9cde3]">Port (587 / 465 / 2525)</label>
                        <input className={inputCls} required value={smtpPort} onChange={(e) => setSmtpPort(e.target.value)} />
                      </div>
                      <div>
                        <label className="text-xs text-[#b9cde3]">SMTP Username</label>
                        <input className={inputCls} value={smtpUser} onChange={(e) => setSmtpUser(e.target.value)} />
                      </div>
                    </>
                  ) : null}
                  <div className="sm:col-span-2">
                    <label className="text-xs text-[#b9cde3]">
                      {smtpType === "custom_smtp" ? "SMTP Password / App Password" : "API Key"} (Stored AES-256-GCM encrypted in SQL)
                    </label>
                    <input className={inputCls} type="password" required value={smtpSecret} onChange={(e) => setSmtpSecret(e.target.value)} />
                  </div>
                  <div className="flex flex-wrap items-center gap-3 sm:col-span-2">
                    <Button type="submit" disabled={savingEmail}>
                      <CheckCircle className="size-4" aria-hidden="true" />
                      {savingEmail ? "Encrypting & Saving..." : "Save Encrypted Email Provider"}
                    </Button>
                    {emailSavedMsg ? (
                      <span data-pa-inline-saved="email" className="inline-flex items-center gap-1.5 text-xs font-medium text-emerald-300">
                        <CheckCircle className="size-3.5" aria-hidden="true" />
                        {emailSavedMsg}
                      </span>
                    ) : null}
                  </div>
                </form>

                {emailProvs.length > 0 ? (
                  <div className="mt-5 space-y-2 border-t border-[#1d2d47] pt-4">
                    {emailProvs.map((p) => (
                      <div key={p.id} className="flex items-center justify-between gap-2 rounded-xl border border-[#1d2d47] bg-[#0d0f16] px-4 py-2.5">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2 text-sm font-semibold text-[#f4f4f8]">
                            <span>{p.name}</span>
                            <Badge tone="brand">{p.provider_type}</Badge>
                          </div>
                          <div className="truncate text-xs text-[#8f98ad]">From: {p.from_email} · Encrypted secret stored: {p.has_secrets ? "Yes" : "No"}</div>
                        </div>
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={busyRowId === p.id}
                          aria-label={`Remove email provider ${p.name}`}
                          onClick={async () => {
                            setBusyRowId(p.id);
                            try {
                              await apiDelete(`/api/v7/me/email-providers/${p.id}`);
                              notify("success", "Removed custom provider (using hosted default).");
                              await loadAll();
                            } catch (err) {
                              notify("error", err instanceof Error ? err.message : "Could not remove email provider.");
                            } finally {
                              setBusyRowId(null);
                            }
                          }}
                        >
                          <Trash01 className="size-4 text-rose-400" aria-hidden="true" />
                        </Button>
                      </div>
                    ))}
                  </div>
                ) : null}
              </Card>
            </div>
          ) : null}
        </main>
      </div>

      <PlaneInfoDrawer
        open={planeDrawerOpen}
        plane={selectedPlane}
        loading={planeDrawerLoading}
        error={planeDrawerError}
        onClose={closePlaneDrawer}
        onRefresh={selectedPlane ? () => void openPlaneInfo(selectedPlane) : undefined}
      />

      <PushGuideModal
        open={guideOpen}
        onClose={() => {
          setGuideOpen(false);
          setModalFeedback(null);
        }}
        onEnablePush={handleEnablePush}
        onSendTestPush={handleTestPush}
        enabling={enablingPush}
        testing={testingPush}
        activeCount={activeSubsCount}
        feedback={modalFeedback}
      />

      {onboardingNeeded ? (
        <OnboardingWizard
          initialState={onboardingState}
          onNotify={notify}
          onComplete={async (openAdvanced) => {
            setOnboardingNeeded(false);
            await loadAll();
            if (openAdvanced) setTab("profiles");
          }}
        />
      ) : null}
    </div>
  );
}
