import React, { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import {
  BellRinging01,
  CheckCircle,
  Clock,
  Compass03,
  HelpCircle,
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
} from "@untitledui/icons";
import { apiDelete, apiGet, apiPatch, apiPost, urlBase64ToUint8Array } from "@/utils/api-client";
import { useAuth } from "@/providers/auth-context";
import { Badge, Button, Card, ToggleSwitch } from "@/components/base/ui-primitives";
import { PushGuideModal } from "@/components/application/push-guide-modal";

type TabId = "overview" | "profiles" | "push" | "summary" | "nodes" | "email";

interface ProfileRow {
  id: string;
  name: string;
  is_active: boolean;
  latitude: number | null;
  longitude: number | null;
  radius_km: number;
  min_alt_ft: number | null;
  max_alt_ft: number | null;
  notifications_enabled: boolean;
}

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
  aircraft_type: string;
  category: string;
  cpa_km: number | null;
  min_alt_ft: number | null;
  rarity_score: number;
  rarity_reasons: string[];
  spotted_at_utc: string;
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
  const [searchParams, setSearchParams] = useSearchParams();
  const initialTab = (searchParams.get("tab") as TabId) || "overview";
  const [tab, setTab] = useState<TabId>(initialTab);
  const [toast, setToast] = useState<{ tone: "success" | "error"; text: string } | null>(null);
  const [guideOpen, setGuideOpen] = useState(false);

  // Data slices
  const [profiles, setProfiles] = useState<ProfileRow[]>([]);
  const [availableCategories, setAvailableCategories] = useState<string[]>([]);
  const [subs, setSubs] = useState<PushSubRow[]>([]);
  const [legacyTg, setLegacyTg] = useState<{ linked: boolean; enabled: boolean; link?: { telegram_username: string; telegram_user_id: number } }>({ linked: false, enabled: false });
  const [rarity, setRarity] = useState<RarityConfig | null>(null);
  const [summaryCfg, setSummaryCfg] = useState<SummaryConfig | null>(null);
  const [summaryHistory, setSummaryHistory] = useState<SummaryArchiveRow[]>([]);
  const [passes, setPasses] = useState<PassRow[]>([]);
  const [nodes, setNodes] = useState<NodeRow[]>([]);
  const [emailProvs, setEmailProvs] = useState<UserEmailProvRow[]>([]);
  const [hostedFrom, setHostedFrom] = useState("planealerts-summary@mail.xtenrore.com");

  // Form states
  const [newProfName, setNewProfName] = useState("Home Horizon");
  const [newProfLat, setNewProfLat] = useState("41.0082");
  const [newProfLon, setNewProfLon] = useState("28.9784");
  const [newProfRadius, setNewProfRadius] = useState("15");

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

  const notify = useCallback((tone: "success" | "error", text: string) => {
    setToast({ tone, text });
    window.setTimeout(() => setToast((cur) => (cur?.text === text ? null : cur)), 4500);
  }, []);

  const loadAll = useCallback(async () => {
    try {
      const [pRes, subRes, tgRes, rRes, sRes, hRes, passRes, nRes, eRes] = await Promise.all([
        apiGet<{ profiles: ProfileRow[]; available_categories: string[] }>("/api/v7/me/profiles"),
        apiGet<{ subscriptions: PushSubRow[] }>("/api/v7/push/subscriptions"),
        apiGet<{ linked: boolean; enabled: boolean; link?: { telegram_username: string; telegram_user_id: number } }>("/api/v7/push/legacy-telegram"),
        apiGet<{ rarity: RarityConfig }>("/api/v7/me/rarity"),
        apiGet<{ settings: SummaryConfig }>("/api/v7/me/daily-summary"),
        apiGet<{ items: SummaryArchiveRow[] }>("/api/v7/me/daily-summary/history"),
        apiGet<{ items: PassRow[] }>("/api/v7/me/passes?limit=25"),
        apiGet<{ nodes: NodeRow[] }>("/api/v7/nodes"),
        apiGet<{ providers: UserEmailProvRow[]; hosted_default_from: string }>("/api/v7/me/email-providers"),
      ]);
      setProfiles(pRes.profiles || []);
      setAvailableCategories(pRes.available_categories || []);
      setSubs(subRes.subscriptions || []);
      setLegacyTg(tgRes);
      setRarity(rRes.rarity);
      setAlwaysRareInput((rRes.rarity.always_rare_types || []).join(", "));
      setIgnoreInput((rRes.rarity.ignore_types || []).join(", "));
      setSummaryCfg(sRes.settings);
      setSummaryHistory(hRes.items || []);
      setPasses(passRes.items || []);
      setNodes(nRes.nodes || []);
      setEmailProvs(eRes.providers || []);
      setHostedFrom(eRes.hosted_default_from || "planealerts-summary@mail.xtenrore.com");
    } catch {
      // Handled by auth guard
    }
  }, []);

  useEffect(() => {
    if (!loading && !user) {
      navigate("/auth", { replace: true });
    } else if (user) {
      void loadAll();
    }
  }, [loading, user, navigate, loadAll]);

  const switchTab = (next: TabId) => {
    setTab(next);
    setSearchParams({ tab: next }, { replace: true });
  };

  const handleEnablePush = async () => {
    setEnablingPush(true);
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
      notify("success", "Native push notifications enabled on this device!");
      await Promise.all([loadAll(), refresh()]);
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not subscribe to push.");
    } finally {
      setEnablingPush(false);
    }
  };

  const handleTestPush = async () => {
    setTestingPush(true);
    try {
      const res = await apiPost<{ ok: boolean; result: { delivered: number; failed: number } }>("/api/v7/push/test", {});
      if (res.ok) {
        notify("success", `Test push delivered to ${res.result.delivered} device(s).`);
      } else {
        notify("error", "Push test did not reach an active device. Check your push guide.");
      }
      await loadAll();
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Test push failed.");
    } finally {
      setTestingPush(false);
    }
  };

  const handleCreateProfile = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      await apiPost("/api/v7/me/profiles", {
        name: newProfName,
        latitude: parseFloat(newProfLat),
        longitude: parseFloat(newProfLon),
        radius_km: parseFloat(newProfRadius),
        activate: true,
      });
      notify("success", `Profile "${newProfName}" saved & activated.`);
      await loadAll();
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not save profile.");
    }
  };

  const handleSaveRarity = async (nextRarity: RarityConfig) => {
    try {
      const parsedAlways = alwaysRareInput.split(",").map((s) => s.trim().toUpperCase()).filter(Boolean);
      const parsedIgnore = ignoreInput.split(",").map((s) => s.trim().toUpperCase()).filter(Boolean);
      const res = await apiPatch<{ rarity: RarityConfig }>("/api/v7/me/rarity", {
        ...nextRarity,
        always_rare_types: parsedAlways,
        ignore_types: parsedIgnore,
      });
      setRarity(res.rarity);
      notify("success", "Rarity rules updated.");
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not save rarity rules.");
    }
  };

  const handleUpdateSummary = async (patch: Partial<SummaryConfig>) => {
    try {
      const res = await apiPatch<{ settings: SummaryConfig }>("/api/v7/me/daily-summary", patch);
      setSummaryCfg(res.settings);
      notify("success", "Daily summary schedule saved.");
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not save summary settings.");
    }
  };

  const handlePreviewSummary = async (deliver: boolean) => {
    try {
      const res = await apiPost<{ summary: { narrative: string; plane_count: number; local_date: string } }>(
        "/api/v7/me/daily-summary/preview",
        { deliver }
      );
      setPreviewResult(res.summary);
      notify("success", deliver ? "Daily summary generated & delivered!" : "Live summary preview ready.");
      if (deliver) await loadAll();
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not generate summary.");
    }
  };

  const handlePairNode = async (e: React.FormEvent) => {
    e.preventDefault();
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
    }
  };

  const handleAddEmailProvider = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const config =
        smtpType === "custom_smtp"
          ? { host: smtpHost, port: parseInt(smtpPort || "587", 10), username: smtpUser, starttls: smtpPort !== "465" }
          : {};
      const secrets = smtpType === "custom_smtp" ? { password: smtpSecret } : { api_key: smtpSecret };
      await apiPost("/api/v7/me/email-providers", {
        name: smtpName,
        provider_type: smtpType,
        from_email: smtpFrom,
        config,
        secrets,
        enabled: true,
      });
      setSmtpSecret("");
      notify("success", "Custom email provider saved (AES-256-GCM encrypted in SQL).");
      await loadAll();
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not add email provider.");
    }
  };

  if (loading || !user) {
    return <div className="flex min-h-screen items-center justify-center bg-[#080d18] text-sm text-[#9cb3cc]">Loading flight deck...</div>;
  }

  const activeSubsCount = subs.filter((s) => Boolean(s.is_active)).length;
  const inputCls =
    "mt-1.5 w-full rounded-xl border border-[#243754] bg-[#091121] px-3 py-2 text-sm text-[#eef4fb] placeholder-[#607a99] focus:border-[#38bdf8] focus:outline-none";

  const navItems: { id: TabId; label: string; icon: React.ComponentType<{ className?: string }> }[] = [
    { id: "overview", label: "Flight Feed", icon: Compass03 },
    { id: "profiles", label: "Locations & Profiles", icon: MarkerPin01 },
    { id: "push", label: "Native Push & Telegram", icon: BellRinging01 },
    { id: "summary", label: "Rarity & Daily AI Summary", icon: Stars02 },
    { id: "nodes", label: "Local Nodes & Leaderboard", icon: Server01 },
    { id: "email", label: "Email & SMTP", icon: Mail01 },
  ];

  return (
    <div className="min-h-screen bg-[#080d18] text-[#eef4fb]">
      {/* Top Bar */}
      <header className="sticky top-0 z-30 border-b border-[#1b2940] bg-[#080d18]/90 backdrop-blur-md">
        <div className="mx-auto flex max-w-7xl items-center justify-between gap-4 px-5 py-3.5 sm:px-8">
          <div className="flex items-center gap-3">
            <Link to="/" className="flex items-center gap-2 text-[#eef4fb] no-underline">
              <span className="flex size-8 items-center justify-center rounded-lg border border-[#243c5e] bg-[#0f1c31]">
                <Plane className="size-4 text-[#38bdf8]" aria-hidden="true" />
              </span>
              <span className="font-display text-base font-bold">Plane Alerts</span>
            </Link>
            <Badge tone="neutral">{user.username}</Badge>
          </div>

          <div className="flex items-center gap-2">
            <Button variant="secondary" size="sm" onClick={() => setGuideOpen(true)}>
              <HelpCircle className="size-4 text-[#38bdf8]" aria-hidden="true" />
              <span className="hidden sm:inline">Guide me through</span>
            </Button>
            {user.role === "owner" || user.role === "admin" ? (
              <Link to="/admin-v7">
                <Button variant="secondary" size="sm">
                  <ShieldTick className="size-4 text-[#38bdf8]" aria-hidden="true" />
                  Admin Panel
                </Button>
              </Link>
            ) : null}
            <Button variant="ghost" size="sm" onClick={() => void logout()}>
              <LogOut01 className="size-4" aria-hidden="true" />
              <span className="hidden sm:inline">Sign out</span>
            </Button>
          </div>
        </div>
      </header>

      {/* Toast feedback */}
      {toast ? (
        <div className="mx-auto max-w-7xl px-5 pt-4 sm:px-8">
          <div
            className={`flex items-center gap-2 rounded-xl border px-4 py-2.5 text-sm ${
              toast.tone === "success"
                ? "border-emerald-500/40 bg-emerald-500/12 text-emerald-200"
                : "border-rose-500/40 bg-rose-500/12 text-rose-200"
            }`}
          >
            <CheckCircle className="size-4 shrink-0" aria-hidden="true" />
            <span>{toast.text}</span>
          </div>
        </div>
      ) : null}

      <div className="mx-auto grid max-w-7xl gap-6 px-5 py-6 sm:px-8 lg:grid-cols-12">
        {/* Sidebar Navigation */}
        <aside className="lg:col-span-3">
          <nav className="flex flex-row gap-1.5 overflow-x-auto pb-2 lg:flex-col lg:pb-0">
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
                      ? "bg-[#38bdf8]/15 text-[#eef4fb] border border-[#38bdf8]/40"
                      : "text-[#9cb3cc] border border-transparent hover:bg-[#101a2d] hover:text-[#eef4fb]"
                  }`}
                >
                  <Icon className={`size-4 ${active ? "text-[#38bdf8]" : ""}`} />
                  {item.label}
                </button>
              );
            })}
          </nav>

          {/* Always-accessible Push Help Card */}
          <Card className="mt-5 hidden border-[#203351] bg-[#0c1527] lg:block">
            <div className="flex items-center gap-2 text-sm font-semibold text-[#eef4fb]">
              <BellRinging01 className="size-4 text-[#38bdf8]" aria-hidden="true" />
              Native Mobile Push
            </div>
            <p className="mt-1.5 text-xs leading-relaxed text-[#9cb3cc]">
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
        <main className="space-y-6 lg:col-span-9">
          {tab === "overview" ? (
            <>
              <div className="grid grid-cols-2 gap-3.5 sm:grid-cols-4">
                <Card className="p-4">
                  <div className="text-xs text-[#8ea7c4]">Connected Push Devices</div>
                  <div className="mt-1 font-mono text-2xl font-bold text-[#38bdf8]">{activeSubsCount}</div>
                </Card>
                <Card className="p-4">
                  <div className="text-xs text-[#8ea7c4]">Active Profiles</div>
                  <div className="mt-1 font-mono text-2xl font-bold text-[#eef4fb]">{profiles.length}</div>
                </Card>
                <Card className="p-4">
                  <div className="text-xs text-[#8ea7c4]">Paired LAN Nodes</div>
                  <div className="mt-1 font-mono text-2xl font-bold text-[#eef4fb]">{nodes.length}</div>
                </Card>
                <Card className="p-4">
                  <div className="text-xs text-[#8ea7c4]">Daily Summary</div>
                  <div className="mt-1 font-mono text-lg font-bold text-[#eef4fb]">
                    {summaryCfg?.enabled ? `${summaryCfg.send_local_time} Local` : "Off"}
                  </div>
                </Card>
              </div>

              <Card>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <h2 className="font-display text-lg font-bold">Recent Spotted Passes &amp; Rarity</h2>
                    <p className="text-xs text-[#9cb3cc]">Overhead passes scored against your personal rarity rules.</p>
                  </div>
                  <Button variant="secondary" size="sm" onClick={() => void loadAll()}>
                    <RefreshCw01 className="size-3.5" aria-hidden="true" />
                    Refresh
                  </Button>
                </div>

                {passes.length === 0 ? (
                  <div className="mt-6 rounded-xl border border-dashed border-[#243754] p-8 text-center text-sm text-[#9cb3cc]">
                    No passes recorded yet. Add your location under <strong>Locations &amp; Profiles</strong> or pair your local ADS-B node to start tracking overhead aircraft.
                  </div>
                ) : (
                  <div className="mt-4 divide-y divide-[#1a2940]">
                    {passes.map((p) => (
                      <div key={p.id} className="flex flex-wrap items-center justify-between gap-3 py-3">
                        <div>
                          <div className="flex items-center gap-2">
                            <span className="font-mono font-semibold text-[#eef4fb]">{p.callsign || p.icao_hex}</span>
                            <Badge tone="neutral">{p.aircraft_type || "UNK"}</Badge>
                            <Badge tone={p.rarity_score >= 75 ? "warning" : p.rarity_score >= 55 ? "brand" : "neutral"}>
                              Rarity {p.rarity_score}/100
                            </Badge>
                          </div>
                          <div className="mt-1 text-xs text-[#8ea7c4]">
                            {(p.rarity_reasons || []).join(" · ") || p.category}
                          </div>
                        </div>
                        <div className="text-right font-mono text-xs text-[#9cb3cc]">
                          {p.cpa_km !== null ? `${p.cpa_km.toFixed(1)} km CPA` : "—"}
                          {p.min_alt_ft !== null ? ` · ${p.min_alt_ft.toLocaleString()} ft` : ""}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </>
          ) : null}

          {tab === "profiles" ? (
            <div className="grid gap-6 md:grid-cols-2">
              <Card>
                <h2 className="font-display text-lg font-bold">Add Spotting Location Profile</h2>
                <p className="mt-1 text-xs text-[#9cb3cc]">Create multiple locations (Home, Airport, Vacation) and switch anytime.</p>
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
                      className="mt-2 w-full accent-[#38bdf8]"
                    />
                  </div>
                  <div className="flex flex-wrap gap-2">
                    <Button type="submit">
                      <Plus className="size-4" aria-hidden="true" />
                      Save &amp; Activate Profile
                    </Button>
                    <Button
                      variant="secondary"
                      onClick={() => {
                        if (!navigator.geolocation) {
                          notify("error", "Geolocation unavailable in this browser.");
                          return;
                        }
                        navigator.geolocation.getCurrentPosition(
                          (pos) => {
                            setNewProfLat(pos.coords.latitude.toFixed(5));
                            setNewProfLon(pos.coords.longitude.toFixed(5));
                            notify("success", "Coordinates updated from GPS.");
                          },
                          () => notify("error", "Could not read GPS location.")
                        );
                      }}
                    >
                      Use My GPS
                    </Button>
                  </div>
                </form>
              </Card>

              <Card>
                <h2 className="font-display text-lg font-bold">Saved Profiles</h2>
                <div className="mt-4 space-y-3">
                  {profiles.length === 0 ? (
                    <p className="text-sm text-[#9cb3cc]">No profiles saved yet.</p>
                  ) : (
                    profiles.map((p) => (
                      <div key={p.id} className="flex items-center justify-between gap-3 rounded-xl border border-[#1e2f4a] bg-[#0a1222] p-3.5">
                        <div>
                          <div className="flex items-center gap-2">
                            <span className="font-semibold text-[#eef4fb]">{p.name}</span>
                            {p.is_active ? <Badge tone="success">Active</Badge> : null}
                          </div>
                          <div className="mt-0.5 font-mono text-xs text-[#8ea7c4]">
                            {p.latitude?.toFixed(4)}, {p.longitude?.toFixed(4)} · {p.radius_km} km
                          </div>
                        </div>
                        <div className="flex items-center gap-1.5">
                          {!p.is_active ? (
                            <Button
                              size="sm"
                              variant="secondary"
                              onClick={async () => {
                                await apiPost(`/api/v7/me/profiles/${p.id}/activate`);
                                notify("success", `Activated "${p.name}".`);
                                await loadAll();
                              }}
                            >
                              Activate
                            </Button>
                          ) : null}
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={async () => {
                              await apiDelete(`/api/v7/me/profiles/${p.id}`);
                              notify("success", "Profile removed.");
                              await loadAll();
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

          {tab === "push" ? (
            <div className="space-y-6">
              <Card>
                <div className="flex flex-wrap items-start justify-between gap-4">
                  <div>
                    <h2 className="font-display text-lg font-bold">Native Push Notifications (iPhone, Android &amp; Desktop)</h2>
                    <p className="mt-1 text-xs text-[#9cb3cc]">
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
                    <div className="rounded-xl border border-dashed border-[#243754] p-6 text-center text-sm text-[#9cb3cc]">
                      No devices connected yet. Click <strong>Help — how do I do this?</strong> to pick Safari, Chrome, Google, or Desktop and connect in 30 seconds.
                    </div>
                  ) : (
                    subs.map((s) => (
                      <div key={s.id} className="flex items-center justify-between gap-3 rounded-xl border border-[#1e2f4a] bg-[#0a1222] px-4 py-3">
                        <div>
                          <div className="flex items-center gap-2">
                            <span className="text-sm font-semibold text-[#eef4fb]">{s.device_label}</span>
                            <Badge tone={s.is_active ? "success" : "danger"}>{s.is_active ? "Connected" : "Expired"}</Badge>
                            <Badge tone="neutral">{s.platform}</Badge>
                          </div>
                          <div className="mt-0.5 text-xs text-[#8ea7c4]">
                            {s.browser} {s.last_push_at ? `· Last push: ${s.last_push_at}` : "· Ready for first alert"}
                          </div>
                        </div>
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={async () => {
                            await apiDelete(`/api/v7/push/subscriptions/${s.id}`);
                            notify("success", "Device disconnected.");
                            await Promise.all([loadAll(), refresh()]);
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
                    <p className="mt-1 text-xs text-[#9cb3cc]">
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
                        await apiPatch("/api/v7/push/legacy-telegram", { enabled: next });
                        setLegacyTg((cur) => ({ ...cur, enabled: next }));
                        notify("success", next ? "Legacy Telegram mirroring enabled." : "Legacy Telegram disabled.");
                      }}
                    />
                  ) : (
                    <div className="rounded-xl border border-[#1d2d47] bg-[#0a1222] px-4 py-3 text-xs text-[#9cb3cc]">
                      No Legacy Telegram account linked. An admin can link an existing Telegram user ID to import your v6 profiles anytime.
                    </div>
                  )}
                </div>
              </Card>
            </div>
          ) : null}

          {tab === "summary" && summaryCfg && rarity ? (
            <div className="space-y-6">
              <Card>
                <ToggleSwitch
                  checked={summaryCfg.enabled}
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
                        value={summaryCfg.send_local_time}
                        onChange={(e) => setSummaryCfg({ ...summaryCfg, send_local_time: e.target.value })}
                      />
                    </div>
                    <div>
                      <label className="text-xs font-medium text-[#b9cde3]">IANA Timezone (DST-Safe)</label>
                      <input
                        className={inputCls}
                        value={summaryCfg.timezone}
                        onChange={(e) => setSummaryCfg({ ...summaryCfg, timezone: e.target.value })}
                        placeholder="Europe/Istanbul"
                      />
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
                        className="mt-2 w-full accent-[#38bdf8]"
                      />
                    </div>
                    <div className="flex flex-wrap gap-2 sm:col-span-2">
                      <Button onClick={() => void handleUpdateSummary(summaryCfg)}>Save Daily Schedule</Button>
                      <Button variant="secondary" onClick={() => void handlePreviewSummary(false)}>
                        Preview Summary Now
                      </Button>
                      <Button variant="secondary" onClick={() => void handlePreviewSummary(true)}>
                        <Send01 className="size-4" aria-hidden="true" />
                        Send Now
                      </Button>
                    </div>
                  </div>
                ) : null}

                {previewResult ? (
                  <div className="mt-4 rounded-xl border border-[#38bdf8]/35 bg-[#0c1a30] p-4">
                    <div className="font-mono text-xs uppercase text-[#38bdf8]">
                      Live Preview ({previewResult.local_date} · {previewResult.plane_count} rare plane(s))
                    </div>
                    <p className="mt-1.5 text-sm leading-relaxed text-[#eef4fb]">{previewResult.narrative}</p>
                  </div>
                ) : null}
              </Card>

              <Card>
                <h2 className="font-display text-lg font-bold">Per-User Rarity Rules</h2>
                <p className="mt-1 text-xs text-[#9cb3cc]">Decide exactly which aircraft count as rare for your daily summary.</p>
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
                      className="mt-2.5 w-full accent-[#38bdf8]"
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
                                ? "border-[#38bdf8] bg-[#38bdf8]/15 text-[#eef4fb]"
                                : "border-[#233654] bg-[#0b1324] text-[#9cb3cc]"
                            }`}
                          >
                            {cat}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                  <div className="sm:col-span-2">
                    <Button onClick={() => void handleSaveRarity(rarity)}>Save Rarity Rules</Button>
                  </div>
                </div>
              </Card>

              <Card>
                <h3 className="font-display text-base font-bold">Past Daily Summaries</h3>
                <div className="mt-3 space-y-3">
                  {summaryHistory.length === 0 ? (
                    <p className="text-xs text-[#9cb3cc]">No daily summaries generated yet.</p>
                  ) : (
                    summaryHistory.map((item) => (
                      <div key={item.id} className="rounded-xl border border-[#1d2d47] bg-[#0a1222] p-4">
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
          ) : null}

          {tab === "nodes" ? (
            <div className="space-y-6">
              <Card>
                <h2 className="font-display text-lg font-bold">Pair a Local Raspberry Pi / LAN Node (Zero Port Forwarding)</h2>
                <p className="mt-1 text-xs text-[#9cb3cc]">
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
                    <Button type="submit" disabled={pairCode.length !== 6}>
                      <Server01 className="size-4" aria-hidden="true" />
                      Pair Local Node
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
                    <p className="text-sm text-[#9cb3cc]">No paired nodes yet.</p>
                  ) : (
                    nodes.map((n) => (
                      <div key={n.id} className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#1d2e49] bg-[#0a1222] p-4">
                        <div>
                          <div className="flex items-center gap-2">
                            <span className={`size-2 rounded-full ${n.is_online ? "bg-emerald-400" : "bg-slate-600"}`} />
                            <span className="font-semibold text-[#eef4fb]">{n.node_name}</span>
                            <Badge tone="brand">Score {n.score}</Badge>
                            <Badge tone={n.public_opt_in ? "success" : "neutral"}>
                              {n.public_opt_in ? "Leaderboard ON" : "Private"}
                            </Badge>
                          </div>
                          <div className="mt-1 text-xs text-[#8ea7c4]">
                            {n.display_handle} · {n.region_label || "Global"} · {n.total_passes_detected} passes ({n.total_rare_passes} rare)
                          </div>
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <Button
                            size="sm"
                            variant="secondary"
                            onClick={async () => {
                              await apiPatch(`/api/v7/nodes/${n.id}`, { public_opt_in: !n.public_opt_in });
                              notify("success", "Leaderboard visibility updated.");
                              await loadAll();
                            }}
                          >
                            {n.public_opt_in ? "Hide from Board" : "Join Board"}
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={async () => {
                              await apiDelete(`/api/v7/nodes/${n.id}`);
                              notify("success", "Node unpaired.");
                              await loadAll();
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
                    <p className="mt-1 text-xs text-[#9cb3cc]">
                      Default hosted delivery uses <code className="font-mono text-[#38bdf8]">{hostedFrom}</code> for free. Self-hosters or power users can plug in their own SMTP (587/465/2525) or Resend/Brevo key below.
                    </p>
                  </div>
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={async () => {
                      try {
                        const r = await apiPost<{ ok: boolean; provider_type: string; error?: string }>("/api/v7/me/email-providers/test");
                        if (r.ok) notify("success", `Test email sent via ${r.provider_type}!`);
                        else notify("error", r.error || "Test email failed.");
                      } catch (err) {
                        notify("error", err instanceof Error ? err.message : "Test email failed.");
                      }
                    }}
                  >
                    <Send01 className="size-4" aria-hidden="true" />
                    Send Test Email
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
                  <div className="sm:col-span-2">
                    <Button type="submit">Save Encrypted Email Provider</Button>
                  </div>
                </form>

                {emailProvs.length > 0 ? (
                  <div className="mt-5 space-y-2 border-t border-[#1d2d47] pt-4">
                    {emailProvs.map((p) => (
                      <div key={p.id} className="flex items-center justify-between rounded-xl border border-[#1d2d47] bg-[#0a1222] px-4 py-2.5">
                        <div>
                          <div className="text-sm font-semibold text-[#eef4fb]">{p.name} <Badge tone="brand">{p.provider_type}</Badge></div>
                          <div className="text-xs text-[#8ea7c4]">From: {p.from_email} · Encrypted secret stored: {p.has_secrets ? "Yes" : "No"}</div>
                        </div>
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={async () => {
                            await apiDelete(`/api/v7/me/email-providers/${p.id}`);
                            notify("success", "Removed custom provider (using hosted default).");
                            await loadAll();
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

      <PushGuideModal
        open={guideOpen}
        onClose={() => setGuideOpen(false)}
        onEnablePush={handleEnablePush}
        onSendTestPush={handleTestPush}
        enabling={enablingPush}
        testing={testingPush}
        activeCount={activeSubsCount}
      />
    </div>
  );
}
