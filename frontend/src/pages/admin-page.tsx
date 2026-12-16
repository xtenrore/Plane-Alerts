import React, { useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  BellRinging01,
  CheckCircle,
  Copy01,
  Key01,
  Mail01,
  Plane,
  Plus,
  RefreshCw01,
  SearchLg,
  Send01,
  Server01,
  ShieldTick,
  Sliders04,
  Trash01,
  Users01,
  Zap,
} from "@untitledui/icons";
import { apiDelete, apiGet, apiPatch, apiPost, copyToClipboard } from "@/utils/api-client";
import { useAuth } from "@/providers/auth-context";
import { Badge, Button, Card, NativeDialog, ToastBanner, ToggleSwitch } from "@/components/base/ui-primitives";

type AdminTab = "settings" | "users" | "telegram" | "push" | "email" | "ops";

interface OverviewData {
  version: string;
  v7_users: { total: number; verified: number; unverified: number; suspended: number; admins: number; active_24h: number; active_sessions: number };
  push_devices: { total: number; active: number; stale: number; by_platform: Record<string, number> };
  linked_nodes: { total: number; online: number; offline: number };
  daily_summaries: { enabled_users: number; total_generated: number; sent_24h: number; failed_24h: number };
  email: { active_email_mode: string; providers_enabled: number; sent_24h: number; queued: number; failed_24h: number };
  legacy_telegram: {
    available: boolean;
    telegram_total_users: number;
    telegram_active_users: number;
    telegram_priority_users: number;
    telegram_delegated_admins: number;
    telegram_notifications_paused: number;
    linked_to_v7_users: number;
    total_notifications: number;
  };
  system: {
    python_version: string;
    uptime_seconds: number;
    v7_db_size_mb: number;
    ssd_free_gb: number | null;
    ssd_total_gb: number | null;
    opensky_keys: { total_keys: number };
  };
}

interface AdminUserRow {
  id: string;
  email: string;
  username: string;
  display_name: string;
  role: "owner" | "admin" | "user";
  is_verified: boolean;
  is_suspended: boolean;
  active_push_devices: number;
  linked_nodes_count: number;
  profiles_count: number;
  telegram_user_id: number | null;
  created_at: string;
}

interface TgUserRow {
  user_id: number;
  username: string;
  first_name: string;
  setup_complete: boolean;
  is_admin: boolean;
  location: { radius_km: number; latitude: number | null; longitude: number | null };
  controls: { priority_enabled: boolean; delay_seconds: number; notifications_enabled: boolean };
  v7_link?: { user_id: string; username: string } | null;
}

interface InviteRow {
  id: string;
  code_prefix: string;
  label: string;
  max_uses: number;
  used_count: number;
  expires_at: string | null;
  revoked_at: string | null;
}

interface PushDevRow {
  id: string;
  username: string;
  email: string;
  device_label: string;
  platform: string;
  browser: string;
  is_active: number;
  fail_count: number;
  last_push_at: string | null;
}

interface EmailProvRow {
  id: string;
  name: string;
  provider_type: string;
  priority: number;
  enabled: boolean;
  from_email: string;
  has_secrets: boolean;
  daily_limit: number;
  sent_today: number;
  last_error: string;
}

interface EmailLogRow {
  id: string;
  recipient_email: string;
  purpose: string;
  subject: string;
  provider_type: string;
  status: string;
  error_message: string;
  created_at: string;
}

interface AuditRow {
  id: string;
  actor_label: string;
  action: string;
  target_type: string;
  target_id: string;
  ip_address: string;
  created_at: string;
}

export function AdminPage() {
  const { user, loading } = useAuth();
  const navigate = useNavigate();
  const [tab, setTab] = useState<AdminTab>("settings");
  const [toast, setToast] = useState<{ id: number; tone: "success" | "error"; text: string } | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  const [overview, setOverview] = useState<OverviewData | null>(null);
  const [sysSettings, setSysSettings] = useState<Record<string, unknown>>({});
  const [invites, setInvites] = useState<InviteRow[]>([]);
  const [newInviteLabel, setNewInviteLabel] = useState("Friend Pass");
  const [newInviteUses, setNewInviteUses] = useState("1");
  const [freshInviteCode, setFreshInviteCode] = useState("");

  // Global search
  const [globalQuery, setGlobalQuery] = useState("");
  const [globalResults, setGlobalResults] = useState<Record<string, unknown[]> | null>(null);

  // Users
  const [userSearch, setUserSearch] = useState("");
  const [users, setUsers] = useState<AdminUserRow[]>([]);
  const [inspectData, setInspectData] = useState<Record<string, unknown> | null>(null);

  // Legacy Telegram Owner Dashboard
  const [tgSearch, setTgSearch] = useState("");
  const [tgUsers, setTgUsers] = useState<TgUserRow[]>([]);
  const [tgNotifs, setTgNotifs] = useState<{ user_id: number; aircraft_icao24: string; aircraft_type: string; distance_km: number; notified_at: string }[]>([]);

  // Push & Broadcast
  const [pushDevices, setPushDevices] = useState<PushDevRow[]>([]);
  const [pushPlatform, setPushPlatform] = useState("");
  const [bcTitle, setBcTitle] = useState("Plane Alerts Announcement");
  const [bcBody, setBcBody] = useState("");
  const [bcTarget, setBcTarget] = useState<"admins" | "all_active">("admins");
  const [bcPreview, setBcPreview] = useState<string>("");

  // Email & Diagnostics
  const [emailProviders, setEmailProviders] = useState<EmailProvRow[]>([]);
  const [emailLogs, setEmailLogs] = useState<EmailLogRow[]>([]);
  const [diagReport, setDiagReport] = useState<{
    ports: { label: string; port: number; open: boolean; detail: string }[];
    dns: { domain: string; root_mx_untouched: boolean | null; records: Record<string, string[]> };
    test_send?: { ok: boolean; provider_type: string; error?: string };
  } | null>(null);
  const [epName, setEpName] = useState("Resend Relay");
  const [epType, setEpType] = useState<"resend" | "brevo" | "custom_smtp" | "local_smtp">("resend");
  const [epFrom, setEpFrom] = useState("planealerts-summary@mail.xtenrore.com");
  const [epHost, setEpHost] = useState("");
  const [epPort, setEpPort] = useState("587");
  const [epSecret, setEpSecret] = useState("");

  // Ops & Audit
  const [auditLogs, setAuditLogs] = useState<AuditRow[]>([]);
  const [auditSearch, setAuditSearch] = useState("");
  const [providersStatus, setProvidersStatus] = useState<Record<string, unknown> | null>(null);
  const [triageQueue, setTriageQueue] = useState<{ issue_id: string; priority_band: string; score: number; title: string; status: string }[]>([]);

  // Per-action busy & modal feedback states
  const [refreshing, setRefreshing] = useState(false);
  const [generatingInvite, setGeneratingInvite] = useState(false);
  const [pruningPush, setPruningPush] = useState(false);
  const [broadcasting, setBroadcasting] = useState(false);
  const [diagnosingEmail, setDiagnosingEmail] = useState(false);
  const [addingProvider, setAddingProvider] = useState(false);
  const [runningSummaries, setRunningSummaries] = useState(false);
  const [busyActionId, setBusyActionId] = useState<string | null>(null);
  const [inspectorFeedback, setInspectorFeedback] = useState<{ tone: "success" | "error"; text: string } | null>(null);

  const userSearchRef = useRef(userSearch);
  const tgSearchRef = useRef(tgSearch);
  const pushPlatformRef = useRef(pushPlatform);
  const auditSearchRef = useRef(auditSearch);
  userSearchRef.current = userSearch;
  tgSearchRef.current = tgSearch;
  pushPlatformRef.current = pushPlatform;
  auditSearchRef.current = auditSearch;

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

  const loadCore = useCallback(async () => {
    setRefreshing(true);
    try {
      const results = await Promise.allSettled([
        apiGet<OverviewData>("/api/v7/admin/overview"),
        apiGet<{ settings: Record<string, unknown> }>("/api/v7/admin/settings"),
        apiGet<{ invites: InviteRow[] }>("/api/v7/admin/invites"),
        apiGet<{ items: AdminUserRow[] }>(`/api/v7/admin/users?q=${encodeURIComponent(userSearchRef.current)}&limit=100`),
        apiGet<{ items: TgUserRow[] }>(`/api/v7/admin/telegram/users?search=${encodeURIComponent(tgSearchRef.current)}&limit=50`),
        apiGet<{ items: { user_id: number; aircraft_icao24: string; aircraft_type: string; distance_km: number; notified_at: string }[] }>("/api/v7/admin/telegram/notifications?limit=25"),
        apiGet<{ items: PushDevRow[] }>(`/api/v7/admin/push-devices?platform=${encodeURIComponent(pushPlatformRef.current)}&limit=100`),
        apiGet<{ providers: EmailProvRow[] }>("/api/v7/admin/email-providers"),
        apiGet<{ items: EmailLogRow[] }>("/api/v7/admin/email-logs?limit=50"),
        apiGet<{ items: AuditRow[] }>(`/api/v7/admin/audit?q=${encodeURIComponent(auditSearchRef.current)}&limit=50`),
        apiGet<Record<string, unknown>>("/api/v7/admin/ops/providers").catch(() => null),
        apiGet<{ issues: { issue_id: string; priority_band: string; score: number; title: string; status: string }[] }>("/api/v7/admin/ops/prediction-lab/queue?limit=30").catch(() => ({ issues: [] })),
      ]);
      const [ov, st, inv, us, tg, tgn, pd, ep, el, au, op, pl] = results;
      if (ov.status === "fulfilled") setOverview(ov.value);
      if (st.status === "fulfilled") setSysSettings(st.value.settings || {});
      if (inv.status === "fulfilled") setInvites(inv.value.invites || []);
      if (us.status === "fulfilled") setUsers(us.value.items || []);
      if (tg.status === "fulfilled") setTgUsers(tg.value.items || []);
      if (tgn.status === "fulfilled") setTgNotifs(tgn.value.items || []);
      if (pd.status === "fulfilled") setPushDevices(pd.value.items || []);
      if (ep.status === "fulfilled") setEmailProviders(ep.value.providers || []);
      if (el.status === "fulfilled") setEmailLogs(el.value.items || []);
      if (au.status === "fulfilled") setAuditLogs(au.value.items || []);
      if (op.status === "fulfilled") setProvidersStatus(op.value);
      if (pl.status === "fulfilled") setTriageQueue(pl.value.issues || []);

      const coreFailed = results.slice(0, 10).every((r) => r.status === "rejected");
      if (coreFailed) {
        notify("error", "Failed to load admin telemetry.");
      }
    } finally {
      setRefreshing(false);
    }
  }, [notify]);

  const filterUsers = async (query: string) => {
    try {
      const us = await apiGet<{ items: AdminUserRow[] }>(`/api/v7/admin/users?q=${encodeURIComponent(query.trim())}&limit=100`);
      setUsers(us.items || []);
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not filter users.");
    }
  };

  const filterTelegram = async (query: string) => {
    try {
      const tg = await apiGet<{ items: TgUserRow[] }>(`/api/v7/admin/telegram/users?search=${encodeURIComponent(query.trim())}&limit=50`);
      setTgUsers(tg.items || []);
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not search legacy Telegram users.");
    }
  };

  const filterPushDevices = async (platform: string) => {
    setPushPlatform(platform);
    try {
      const pd = await apiGet<{ items: PushDevRow[] }>(`/api/v7/admin/push-devices?platform=${encodeURIComponent(platform)}&limit=100`);
      setPushDevices(pd.items || []);
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not filter push devices.");
    }
  };

  const filterAudit = async (query: string) => {
    try {
      const au = await apiGet<{ items: AuditRow[] }>(`/api/v7/admin/audit?q=${encodeURIComponent(query.trim())}&limit=50`);
      setAuditLogs(au.items || []);
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not filter audit logs.");
    }
  };

  useEffect(() => {
    if (!loading) {
      if (!user) {
        navigate("/auth", { replace: true });
      } else if (user.role !== "owner" && user.role !== "admin") {
        navigate("/app", { replace: true });
      } else {
        void loadCore();
      }
    }
  }, [loading, user, navigate, loadCore]);

  const patchSetting = async (patch: Record<string, unknown>) => {
    try {
      const res = await apiPatch<{ settings: Record<string, unknown> }>("/api/v7/admin/settings", patch);
      setSysSettings(res.settings);
      notify("success", "System setting updated live (zero restart).");
      await loadCore();
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Could not update setting.");
    }
  };

  const runGlobalSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!globalQuery.trim()) {
      setGlobalResults(null);
      return;
    }
    try {
      const res = await apiGet<Record<string, unknown[]>>(`/api/v7/admin/search?q=${encodeURIComponent(globalQuery.trim())}&scope=all&limit=15`);
      setGlobalResults(res);
    } catch (err) {
      notify("error", err instanceof Error ? err.message : "Search failed.");
    }
  };

  if (loading || !user || (user.role !== "owner" && user.role !== "admin")) {
    return <div className="flex min-h-screen items-center justify-center bg-[#080d18] text-sm text-[#9cb3cc]">Authorizing admin session...</div>;
  }

  const inputCls =
    "mt-1 w-full rounded-xl border border-[#243754] bg-[#091121] px-3 py-2 text-sm text-[#eef4fb] placeholder-[#607a99] focus:border-[#38bdf8] focus:outline-none";

  return (
    <div className="min-h-screen bg-[#080d18] text-[#eef4fb]">
      {/* Header */}
      <header className="sticky top-0 z-30 border-b border-[#1b2940] bg-[#080d18]/92 backdrop-blur-md">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-5 py-3.5 sm:px-8">
          <div className="flex items-center gap-3">
            <Link to="/app" className="flex items-center gap-2 text-[#eef4fb] no-underline">
              <span className="flex size-8 items-center justify-center rounded-lg border border-[#243c5e] bg-[#0f1c31]">
                <Plane className="size-4 text-[#38bdf8]" aria-hidden="true" />
              </span>
              <span className="font-display text-base font-bold">Plane Alerts Admin</span>
            </Link>
            <Badge tone="brand">{user.role.toUpperCase()}</Badge>
            <Badge tone="neutral">Unified v7 + Telegram Owner</Badge>
          </div>

          <form onSubmit={runGlobalSearch} className="flex flex-1 max-w-md items-center gap-2">
            <div className="relative flex-1">
              <SearchLg className="pointer-events-none absolute left-3 top-2.5 size-4 text-[#7892b0]" aria-hidden="true" />
              <input
                value={globalQuery}
                onChange={(e) => setGlobalQuery(e.target.value)}
                placeholder="Global search: users, @telegram, devices, nodes, emails..."
                className="w-full rounded-xl border border-[#233654] bg-[#0d1628] py-2 pl-9 pr-3 text-xs text-[#eef4fb] placeholder-[#6e87a6] focus:border-[#38bdf8] focus:outline-none"
              />
            </div>
            <Button type="submit" size="sm" variant="secondary">Search</Button>
          </form>

          <div className="flex items-center gap-2">
            <Button size="sm" variant="secondary" disabled={refreshing} onClick={() => void loadCore()}>
              <RefreshCw01 className="size-3.5" aria-hidden="true" />
              {refreshing ? "Refreshing..." : "Refresh"}
            </Button>
            <Link to="/app">
              <Button size="sm" variant="ghost">Back to App</Button>
            </Link>
          </div>
        </div>
      </header>

      <ToastBanner toast={toast} onDismiss={() => setToast(null)} />

      <div className="mx-auto max-w-7xl space-y-6 px-5 py-6 sm:px-8">

        {/* Global Search Results Drawer */}
        {globalResults ? (
          <Card className="border-[#38bdf8]/40 bg-[#0c182c]">
            <div className="flex items-center justify-between">
              <h2 className="font-display text-sm font-bold text-[#38bdf8]">Global Search Results for "{globalQuery}"</h2>
              <Button size="sm" variant="ghost" onClick={() => { setGlobalResults(null); setGlobalQuery(""); }}>Clear</Button>
            </div>
            <div className="mt-3 grid gap-3 sm:grid-cols-3 lg:grid-cols-6 text-xs">
              {(["users", "telegram", "devices", "nodes", "emails", "audit"] as const).map((k) => (
                <div key={k} className="rounded-xl border border-[#1d304d] bg-[#091222] p-3">
                  <div className="font-mono uppercase text-[#8ea7c4]">{k}</div>
                  <div className="mt-1 font-mono text-lg font-bold text-[#eef4fb]">{(globalResults[k] || []).length}</div>
                </div>
              ))}
            </div>
          </Card>
        ) : null}

        {/* Live Executive KPI Grid */}
        {overview ? (
          <div className="grid grid-cols-2 gap-3.5 sm:grid-cols-3 lg:grid-cols-6">
            <Card className="p-4">
              <div className="flex items-center justify-between text-xs text-[#8ea7c4]">
                <span>Push Connected</span>
                <BellRinging01 className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
              </div>
              <div className="mt-1 font-mono text-2xl font-bold text-[#38bdf8]">{overview.push_devices.active}</div>
              <div className="mt-1 text-[11px] text-[#8ea7c4]">
                iOS {overview.push_devices.by_platform.ios_pwa || 0} · And {overview.push_devices.by_platform.android || 0} · Desk {overview.push_devices.by_platform.desktop || 0}
              </div>
            </Card>

            <Card className="p-4">
              <div className="text-xs text-[#8ea7c4]">v7 Users</div>
              <div className="mt-1 font-mono text-2xl font-bold text-[#eef4fb]">{overview.v7_users.total}</div>
              <div className="mt-1 text-[11px] text-[#8ea7c4]">
                {overview.v7_users.verified} verified · {overview.v7_users.suspended} susp
              </div>
            </Card>

            <Card className="p-4">
              <div className="text-xs text-[#8ea7c4]">Legacy Telegram</div>
              <div className="mt-1 font-mono text-2xl font-bold text-[#eef4fb]">{overview.legacy_telegram.telegram_total_users}</div>
              <div className="mt-1 text-[11px] text-[#8ea7c4]">
                {overview.legacy_telegram.telegram_priority_users} priority · {overview.legacy_telegram.linked_to_v7_users} linked
              </div>
            </Card>

            <Card className="p-4">
              <div className="text-xs text-[#8ea7c4]">Paired LAN Nodes</div>
              <div className="mt-1 font-mono text-2xl font-bold text-emerald-300">{overview.linked_nodes.online}</div>
              <div className="mt-1 text-[11px] text-[#8ea7c4]">{overview.linked_nodes.total} total paired</div>
            </Card>

            <Card className="p-4">
              <div className="text-xs text-[#8ea7c4]">Email (24h)</div>
              <div className="mt-1 font-mono text-2xl font-bold text-[#eef4fb]">{overview.email.sent_24h}</div>
              <div className="mt-1 text-[11px] text-[#8ea7c4]">
                {overview.email.queued} queued · {overview.email.failed_24h} failed
              </div>
            </Card>

            <Card className="p-4">
              <div className="text-xs text-[#8ea7c4]">SSD &amp; SQLite WAL</div>
              <div className="mt-1 font-mono text-2xl font-bold text-[#eef4fb]">
                {overview.system.ssd_free_gb !== null ? `${overview.system.ssd_free_gb} GB` : "OK"}
              </div>
              <div className="mt-1 text-[11px] text-[#8ea7c4]">v7 DB {overview.system.v7_db_size_mb} MB</div>
            </Card>
          </div>
        ) : null}

        {/* Admin Section Tabs */}
        <div className="flex flex-wrap gap-2 border-b border-[#1b2b44] pb-3">
          {(
            [
              ["settings", "Access & Settings", Sliders04],
              ["users", "v7 Users", Users01],
              ["telegram", "Legacy Telegram Owner", Zap],
              ["push", "Push & Broadcast", BellRinging01],
              ["email", "Email & SMTP", Mail01],
              ["ops", "Flight Ops & Audit", Activity],
            ] as const
          ).map(([id, label, Icon]) => (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={`inline-flex items-center gap-2 rounded-xl border px-3.5 py-2 text-xs font-semibold transition-colors cursor-pointer ${
                tab === id
                  ? "border-[#38bdf8] bg-[#38bdf8]/15 text-[#eef4fb]"
                  : "border-[#1f304c] bg-[#0e172a] text-[#9cb3cc] hover:text-[#eef4fb]"
              }`}
            >
              <Icon className="size-4" aria-hidden="true" />
              {label}
            </button>
          ))}
        </div>

        {/* TAB 1: ACCESS, SETTINGS & INVITES */}
        {tab === "settings" ? (
          <div className="grid gap-6 lg:grid-cols-12">
            <Card className="min-w-0 space-y-4 lg:col-span-7">
              <h2 className="font-display text-lg font-bold">Registration, Security &amp; Platform Toggles</h2>
              <ToggleSwitch
                checked={Boolean(sysSettings.public_signups_enabled)}
                label="Public Signups Enabled"
                description="Allow anyone to register an account on planealerts.xtenrore.com."
                onChange={(v) => void patchSetting({ public_signups_enabled: v })}
              />
              <ToggleSwitch
                checked={Boolean(sysSettings.require_email_verification)}
                label="Require 6-Digit Email Verification Code"
                description="New signups must verify a 6-digit code sent via email before logging in."
                onChange={(v) => void patchSetting({ require_email_verification: v })}
              />
              <ToggleSwitch
                checked={Boolean(sysSettings.invite_only_mode)}
                label="Invite-Code Only Mode"
                description="Require a valid PA-XXXX-XXXX-XXXX invite code to register."
                onChange={(v) => void patchSetting({ invite_only_mode: v })}
              />
              <ToggleSwitch
                checked={Boolean(sysSettings.daily_summaries_global_enabled)}
                label="Daily Rare-Planes AI Summaries Active"
                onChange={(v) => void patchSetting({ daily_summaries_global_enabled: v })}
              />
              <ToggleSwitch
                checked={Boolean(sysSettings.community_relay_enabled)}
                label="Community LAN-to-Cloud WebSocket Relay Enabled"
                description="Allow self-hosted Raspberry Pis (0.0.0.0) to pair with zero port forwarding."
                onChange={(v) => void patchSetting({ community_relay_enabled: v })}
              />
              <ToggleSwitch
                checked={Boolean(sysSettings.maintenance_mode)}
                label="Maintenance Mode"
                description="Pause new signups and show maintenance notice."
                onChange={(v) => void patchSetting({ maintenance_mode: v })}
              />
              <ToggleSwitch
                checked={Boolean(sysSettings.read_only_lockdown)}
                label="Emergency Read-Only Lockdown"
                description="Temporarily block all non-admin write actions while keeping admins unlocked."
                onChange={(v) => void patchSetting({ read_only_lockdown: v })}
              />

              <div className="grid gap-3 border-t border-[#1d2d47] pt-4 sm:grid-cols-2">
                <div>
                  <label className="text-xs text-[#b9cde3]">Active Email Mode</label>
                  <select
                    className={inputCls}
                    value={String(sysSettings.active_email_mode || "auto_failover")}
                    onChange={(e) => void patchSetting({ active_email_mode: e.target.value })}
                  >
                    <option value="auto_failover">Auto-Failover Pool (Recommended)</option>
                    <option value="resend">Resend API (mail.xtenrore.com)</option>
                    <option value="local_smtp">Local Postfix SMTP</option>
                    <option value="custom_smtp">Custom External SMTP</option>
                    <option value="cloudflare_worker">Cloudflare Email Worker</option>
                  </select>
                </div>
                <div>
                  <label className="text-xs text-[#b9cde3]">Server Exposure Mode</label>
                  <select
                    className={inputCls}
                    value={String(sysSettings.exposure_mode || "lan_only")}
                    onChange={(e) => void patchSetting({ exposure_mode: e.target.value })}
                  >
                    <option value="hosted">Hosted Cloud (planealerts.xtenrore.com)</option>
                    <option value="lan_plus_cloud">LAN (0.0.0.0) + Cloud Relay</option>
                    <option value="lan_only">LAN Only (0.0.0.0)</option>
                  </select>
                </div>
              </div>
            </Card>

            <Card className="min-w-0 space-y-4 lg:col-span-5">
              <h2 className="font-display text-lg font-bold">Invite Code Generator</h2>
              <div className="grid grid-cols-3 gap-2">
                <input
                  className={`${inputCls} col-span-2 mt-0`}
                  value={newInviteLabel}
                  onChange={(e) => setNewInviteLabel(e.target.value)}
                  placeholder="Label"
                />
                <input
                  className={`${inputCls} mt-0`}
                  type="number"
                  min="1"
                  max="100"
                  value={newInviteUses}
                  onChange={(e) => setNewInviteUses(e.target.value)}
                />
              </div>
              <Button
                className="w-full"
                disabled={generatingInvite}
                onClick={async () => {
                  const uses = parseInt(newInviteUses || "1", 10);
                  if (Number.isNaN(uses) || uses < 1 || uses > 1000) {
                    notify("error", "Max uses must be between 1 and 1000.");
                    return;
                  }
                  setGeneratingInvite(true);
                  try {
                    const res = await apiPost<{ code: string }>("/api/v7/admin/invites", {
                      label: newInviteLabel.trim(),
                      max_uses: uses,
                    });
                    setFreshInviteCode(res.code);
                    notify("success", "Invite code created! Copy it now — stored hashed in SQL.");
                    await loadCore();
                  } catch (err) {
                    notify("error", err instanceof Error ? err.message : "Could not create invite code.");
                  } finally {
                    setGeneratingInvite(false);
                  }
                }}
              >
                <Key01 className="size-4" aria-hidden="true" />
                {generatingInvite ? "Generating..." : "Generate Invite Code"}
              </Button>

              {freshInviteCode ? (
                <div className="flex items-center justify-between gap-2 rounded-xl border border-[#38bdf8]/40 bg-[#0a1a30] px-3.5 py-2.5">
                  <code className="truncate font-mono text-sm font-bold text-[#38bdf8]">{freshInviteCode}</code>
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={async () => {
                      const ok = await copyToClipboard(freshInviteCode);
                      notify(ok ? "success" : "error", ok ? "Invite code copied!" : "Copy failed — select and copy manually.");
                    }}
                  >
                    <Copy01 className="size-3.5" aria-hidden="true" />
                    Copy
                  </Button>
                </div>
              ) : null}

              <div className="space-y-2 border-t border-[#1d2d47] pt-3">
                {invites.map((inv) => (
                  <div key={inv.id} className="flex items-center justify-between rounded-xl border border-[#1c2c46] bg-[#0a1222] px-3 py-2 text-xs">
                    <div className="min-w-0">
                      <span className="font-mono font-semibold text-[#eef4fb]">{inv.code_prefix}</span>{" "}
                      <span className="text-[#8ea7c4]">({inv.label || "Invite"})</span>
                      <div className="text-[11px] text-[#7e98b6]">
                        Used {inv.used_count}/{inv.max_uses} {inv.revoked_at ? "· Revoked" : ""}
                      </div>
                    </div>
                    {!inv.revoked_at ? (
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={busyActionId === inv.id}
                        aria-label={`Revoke invite ${inv.code_prefix}`}
                        onClick={async () => {
                          setBusyActionId(inv.id);
                          try {
                            await apiDelete(`/api/v7/admin/invites/${inv.id}`);
                            notify("success", "Invite revoked.");
                            await loadCore();
                          } catch (err) {
                            notify("error", err instanceof Error ? err.message : "Could not revoke invite.");
                          } finally {
                            setBusyActionId(null);
                          }
                        }}
                      >
                        <Trash01 className="size-3.5 text-rose-400" aria-hidden="true" />
                      </Button>
                    ) : null}
                  </div>
                ))}
              </div>
            </Card>
          </div>
        ) : null}

        {/* TAB 2: v7 USERS & INSPECTOR */}
        {tab === "users" ? (
          <Card>
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
              <h2 className="font-display text-lg font-bold">v7 Platform Users ({users.length})</h2>
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  void filterUsers(userSearch);
                }}
                className="flex items-center gap-2"
              >
                <input
                  value={userSearch}
                  onChange={(e) => setUserSearch(e.target.value)}
                  placeholder="Search email, username, ID..."
                  className="rounded-xl border border-[#233654] bg-[#091121] px-3 py-1.5 text-xs text-[#eef4fb]"
                />
                <Button type="submit" size="sm" variant="secondary">Filter</Button>
              </form>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead>
                  <tr className="border-b border-[#1c2d48] font-mono uppercase text-[#8ea7c4]">
                    <th className="px-3 py-2.5">User</th>
                    <th className="px-3 py-2.5">Role &amp; Status</th>
                    <th className="px-3 py-2.5">Push / Nodes</th>
                    <th className="px-3 py-2.5 text-right">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#18263d]">
                  {users.map((u) => (
                    <tr key={u.id}>
                      <td className="px-3 py-3">
                        <div className="font-semibold text-[#eef4fb]">{u.username}</div>
                        <div className="text-[#8ea7c4]">{u.email}</div>
                      </td>
                      <td className="px-3 py-3">
                        <div className="flex flex-wrap gap-1.5">
                          <Badge tone={u.role === "owner" ? "brand" : "neutral"}>{u.role}</Badge>
                          <Badge tone={u.is_verified ? "success" : "warning"}>{u.is_verified ? "Verified" : "Unverified"}</Badge>
                          {u.is_suspended ? <Badge tone="danger">Suspended</Badge> : null}
                        </div>
                      </td>
                      <td className="px-3 py-3 font-mono text-[#c5d6e9]">
                        {u.active_push_devices} push · {u.linked_nodes_count} nodes · {u.profiles_count} prof
                      </td>
                      <td className="px-3 py-3 text-right">
                        <div className="flex flex-wrap justify-end gap-1.5">
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={busyActionId === `inspect-${u.id}`}
                            onClick={async () => {
                              setBusyActionId(`inspect-${u.id}`);
                              setInspectorFeedback(null);
                              try {
                                const d = await apiGet<Record<string, unknown>>(`/api/v7/admin/users/${u.id}`);
                                setInspectData(d);
                              } catch (err) {
                                notify("error", err instanceof Error ? err.message : "Could not load user details.");
                              } finally {
                                setBusyActionId(null);
                              }
                            }}
                          >
                            {busyActionId === `inspect-${u.id}` ? "Loading..." : "Inspect"}
                          </Button>
                          {!u.is_verified ? (
                            <Button
                              size="sm"
                              variant="secondary"
                              disabled={busyActionId === `verify-${u.id}`}
                              onClick={async () => {
                                setBusyActionId(`verify-${u.id}`);
                                try {
                                  await apiPatch(`/api/v7/admin/users/${u.id}`, { is_verified: true });
                                  notify("success", `Force-verified ${u.username}.`);
                                  await loadCore();
                                } catch (err) {
                                  notify("error", err instanceof Error ? err.message : "Could not verify user.");
                                } finally {
                                  setBusyActionId(null);
                                }
                              }}
                            >
                              Verify
                            </Button>
                          ) : null}
                          {u.id !== user.id ? (
                            <Button
                              size="sm"
                              variant={u.is_suspended ? "secondary" : "danger"}
                              disabled={busyActionId === `suspend-${u.id}`}
                              onClick={async () => {
                                setBusyActionId(`suspend-${u.id}`);
                                try {
                                  await apiPatch(`/api/v7/admin/users/${u.id}`, { is_suspended: !u.is_suspended });
                                  notify("success", u.is_suspended ? "User unsuspended." : "User suspended & sessions revoked.");
                                  await loadCore();
                                } catch (err) {
                                  notify("error", err instanceof Error ? err.message : "Could not update suspension state.");
                                } finally {
                                  setBusyActionId(null);
                                }
                              }}
                            >
                              {u.is_suspended ? "Unsuspend" : "Suspend"}
                            </Button>
                          ) : null}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>
        ) : null}

        {/* TAB 3: COMBINED LEGACY TELEGRAM OWNER DASHBOARD */}
        {tab === "telegram" ? (
          <div className="space-y-6">
            <Card>
              <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className="font-display text-lg font-bold">Combined Legacy Telegram Owner Control Center</h2>
                  <p className="text-xs text-[#9cb3cc]">
                    Manage legacy @PlaneSpotterXYZBot priority cadence, evaluation delay, radius, monitoring, and delegated admin directly from v7 Admin.
                  </p>
                </div>
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    void filterTelegram(tgSearch);
                  }}
                  className="flex items-center gap-2"
                >
                  <input
                    value={tgSearch}
                    onChange={(e) => setTgSearch(e.target.value)}
                    placeholder="Search @username, name, Telegram ID..."
                    className="rounded-xl border border-[#233654] bg-[#091121] px-3 py-1.5 text-xs text-[#eef4fb]"
                  />
                  <Button type="submit" size="sm" variant="secondary">Search</Button>
                </form>
              </div>

              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead>
                    <tr className="border-b border-[#1c2d48] font-mono uppercase text-[#8ea7c4]">
                      <th className="px-3 py-2.5">Telegram User</th>
                      <th className="px-3 py-2.5">Priority / Delay / Radius</th>
                      <th className="px-3 py-2.5">Status</th>
                      <th className="px-3 py-2.5 text-right">Owner Controls</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[#18263d]">
                    {tgUsers.length === 0 ? (
                      <tr><td colSpan={4} className="px-3 py-6 text-center text-[#8ea7c4]">No legacy Telegram users found in this SQLite store.</td></tr>
                    ) : (
                      tgUsers.map((t) => (
                        <tr key={t.user_id}>
                          <td className="px-3 py-3">
                            <div className="font-semibold text-[#eef4fb]">@{t.username || "no_handle"} ({t.first_name || "User"})</div>
                            <div className="font-mono text-[11px] text-[#8ea7c4]">ID: {t.user_id} {t.v7_link ? `· Linked to ${t.v7_link.username}` : ""}</div>
                          </td>
                          <td className="px-3 py-3 font-mono text-[#c5d6e9]">
                            {t.controls.priority_enabled ? "PRIORITY 5s" : "Standard"} · {t.controls.delay_seconds}s · {t.location.radius_km} km
                          </td>
                          <td className="px-3 py-3">
                            <div className="flex gap-1.5">
                              <Badge tone={t.setup_complete ? "success" : "neutral"}>{t.setup_complete ? "Monitoring" : "Paused"}</Badge>
                              <Badge tone={t.controls.notifications_enabled ? "brand" : "warning"}>{t.controls.notifications_enabled ? "Notify ON" : "Muted"}</Badge>
                            </div>
                          </td>
                          <td className="px-3 py-3 text-right">
                            <div className="flex flex-wrap justify-end gap-1.5">
                              <Button
                                size="sm"
                                variant="secondary"
                                disabled={busyActionId === `tg-prio-${t.user_id}`}
                                onClick={async () => {
                                  setBusyActionId(`tg-prio-${t.user_id}`);
                                  try {
                                    await apiPatch(`/api/v7/admin/telegram/users/${t.user_id}/controls`, {
                                      priority_enabled: !t.controls.priority_enabled,
                                    });
                                    notify("success", "Telegram priority toggled.");
                                    await loadCore();
                                  } catch (err) {
                                    notify("error", err instanceof Error ? err.message : "Could not toggle Telegram priority.");
                                  } finally {
                                    setBusyActionId(null);
                                  }
                                }}
                              >
                                {t.controls.priority_enabled ? "Unset Priority" : "Set Priority"}
                              </Button>
                              <Button
                                size="sm"
                                variant="secondary"
                                disabled={busyActionId === `tg-mute-${t.user_id}`}
                                onClick={async () => {
                                  setBusyActionId(`tg-mute-${t.user_id}`);
                                  try {
                                    await apiPatch(`/api/v7/admin/telegram/users/${t.user_id}/controls`, {
                                      notifications_enabled: !t.controls.notifications_enabled,
                                    });
                                    notify("success", "Telegram notification state updated.");
                                    await loadCore();
                                  } catch (err) {
                                    notify("error", err instanceof Error ? err.message : "Could not update Telegram mute state.");
                                  } finally {
                                    setBusyActionId(null);
                                  }
                                }}
                              >
                                {t.controls.notifications_enabled ? "Mute" : "Unmute"}
                              </Button>
                              <Button
                                size="sm"
                                variant="ghost"
                                disabled={busyActionId === `tg-reset-${t.user_id}`}
                                onClick={async () => {
                                  setBusyActionId(`tg-reset-${t.user_id}`);
                                  try {
                                    await apiPost(`/api/v7/admin/telegram/users/${t.user_id}/reset-controls`);
                                    notify("success", "Telegram controls reset.");
                                    await loadCore();
                                  } catch (err) {
                                    notify("error", err instanceof Error ? err.message : "Could not reset Telegram controls.");
                                  } finally {
                                    setBusyActionId(null);
                                  }
                                }}
                              >
                                Reset
                              </Button>
                            </div>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </Card>

            <Card>
              <h3 className="font-display text-base font-bold">Recent Legacy Telegram Notifications</h3>
              <div className="mt-3 space-y-1.5 text-xs">
                {tgNotifs.length === 0 ? (
                  <p className="text-[#8ea7c4]">No legacy notifications recorded in this database.</p>
                ) : (
                  tgNotifs.map((n, idx) => (
                    <div key={`${n.aircraft_icao24}-${idx}`} className="flex justify-between rounded-lg border border-[#192840] bg-[#0a1222] px-3 py-2 font-mono">
                      <span>TG #{n.user_id} · {n.aircraft_type || n.aircraft_icao24}</span>
                      <span className="text-[#8ea7c4]">{n.notified_at}</span>
                    </div>
                  ))
                )}
              </div>
            </Card>
          </div>
        ) : null}

        {/* TAB 4: PUSH DEVICES & SYSTEM BROADCAST */}
        {tab === "push" ? (
          <div className="grid gap-6 lg:grid-cols-12">
            <Card className="min-w-0 lg:col-span-7">
              <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
                <h2 className="font-display text-lg font-bold">Connected Push Devices ({pushDevices.length})</h2>
                <div className="flex gap-2">
                  <select
                    value={pushPlatform}
                    onChange={(e) => void filterPushDevices(e.target.value)}
                    className="rounded-xl border border-[#233654] bg-[#091121] px-2.5 py-1.5 text-xs text-[#eef4fb]"
                  >
                    <option value="">All Platforms</option>
                    <option value="ios_pwa">iPhone / iPad PWA</option>
                    <option value="android">Android</option>
                    <option value="desktop">Desktop</option>
                  </select>
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={pruningPush}
                    onClick={async () => {
                      setPruningPush(true);
                      try {
                        const r = await apiPost<{ removed: number }>("/api/v7/admin/push-devices/prune-stale");
                        notify("success", `Pruned ${r.removed} stale subscription(s).`);
                        await loadCore();
                      } catch (err) {
                        notify("error", err instanceof Error ? err.message : "Could not prune stale subscriptions.");
                      } finally {
                        setPruningPush(false);
                      }
                    }}
                  >
                    {pruningPush ? "Pruning..." : "Prune Stale"}
                  </Button>
                </div>
              </div>
              <div className="space-y-2 text-xs">
                {pushDevices.length === 0 ? (
                  <p className="text-[#8ea7c4]">No push subscriptions registered yet.</p>
                ) : (
                  pushDevices.map((d) => (
                    <div key={d.id} className="flex items-center justify-between gap-2 rounded-xl border border-[#1d2d47] bg-[#0a1222] px-3.5 py-2.5">
                      <div className="min-w-0">
                        <div className="font-semibold text-[#eef4fb]">{d.device_label} <Badge tone="neutral">{d.platform}</Badge></div>
                        <div className="truncate text-[#8ea7c4]">{d.username} ({d.email}) · {d.browser}</div>
                      </div>
                      <Badge tone={d.is_active ? "success" : "danger"}>{d.is_active ? "Active" : `Expired (${d.fail_count})`}</Badge>
                    </div>
                  ))
                )}
              </div>
            </Card>

            <Card className="min-w-0 space-y-3.5 lg:col-span-5">
              <h2 className="font-display text-lg font-bold">System Push Broadcast</h2>
              <div>
                <label className="text-xs text-[#b9cde3]">Target Audience</label>
                <select className={inputCls} value={bcTarget} onChange={(e) => setBcTarget(e.target.value as "admins" | "all_active")}>
                  <option value="admins">Admins &amp; Owners Only</option>
                  <option value="all_active">All Active Connected Devices</option>
                </select>
              </div>
              <div>
                <label className="text-xs text-[#b9cde3]">Title</label>
                <input className={inputCls} value={bcTitle} onChange={(e) => setBcTitle(e.target.value)} />
              </div>
              <div>
                <label className="text-xs text-[#b9cde3]">Message</label>
                <textarea className={inputCls} rows={3} value={bcBody} onChange={(e) => setBcBody(e.target.value)} placeholder="Release update or maintenance alert..." />
              </div>
              <div className="flex flex-wrap gap-2">
                <Button
                  variant="secondary"
                  disabled={broadcasting || !bcBody.trim()}
                  onClick={async () => {
                    setBroadcasting(true);
                    try {
                      const r = await apiPost<{ target_devices: number }>("/api/v7/admin/push-devices/broadcast", {
                        title: bcTitle.trim() || "Plane Alerts Announcement",
                        body: bcBody.trim(),
                        target: bcTarget,
                        dry_run: true,
                      });
                      setBcPreview(`Dry-run: would reach ${r.target_devices} active device(s).`);
                      notify("success", `Dry-run complete: ${r.target_devices} target device(s).`);
                    } catch (err) {
                      notify("error", err instanceof Error ? err.message : "Dry-run preview failed.");
                    } finally {
                      setBroadcasting(false);
                    }
                  }}
                >
                  Dry-Run Preview
                </Button>
                <Button
                  disabled={broadcasting || !bcBody.trim()}
                  onClick={async () => {
                    setBroadcasting(true);
                    try {
                      const r = await apiPost<{ delivered: number; failed: number }>("/api/v7/admin/push-devices/broadcast", {
                        title: bcTitle.trim() || "Plane Alerts Announcement",
                        body: bcBody.trim(),
                        target: bcTarget,
                        dry_run: false,
                      });
                      notify("success", `Broadcast sent: ${r.delivered} delivered, ${r.failed} failed.`);
                      setBcPreview("");
                    } catch (err) {
                      notify("error", err instanceof Error ? err.message : "Broadcast failed.");
                    } finally {
                      setBroadcasting(false);
                    }
                  }}
                >
                  <Send01 className="size-4" aria-hidden="true" />
                  {broadcasting ? "Sending..." : "Send Broadcast"}
                </Button>
              </div>
              {bcPreview ? <p className="text-xs text-[#38bdf8]">{bcPreview}</p> : null}
            </Card>
          </div>
        ) : null}

        {/* TAB 5: EMAIL, SMTP & LIVE DIAGNOSTICS */}
        {tab === "email" ? (
          <div className="space-y-6">
            <Card>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className="font-display text-lg font-bold">Live Mail &amp; DNS Diagnostics (mail.xtenrore.com)</h2>
                  <p className="text-xs text-[#9cb3cc]">Probes ports 443/587/465/25, verifies DKIM/SPF/MX, and confirms root xtenrore.com iCloud Mail MX is untouched.</p>
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="secondary"
                    disabled={diagnosingEmail}
                    onClick={async () => {
                      setDiagnosingEmail(true);
                      try {
                        const rep = await apiPost<typeof diagReport>("/api/v7/admin/email/diagnose", { domain: "mail.xtenrore.com", send_test: false });
                        setDiagReport(rep);
                        notify("success", "Live port & DNS diagnostic complete.");
                      } catch (err) {
                        notify("error", err instanceof Error ? err.message : "Email diagnostic failed.");
                      } finally {
                        setDiagnosingEmail(false);
                      }
                    }}
                  >
                    {diagnosingEmail ? "Probing..." : "Run Port & DNS Check"}
                  </Button>
                  <Button
                    disabled={diagnosingEmail}
                    onClick={async () => {
                      setDiagnosingEmail(true);
                      try {
                        const rep = await apiPost<typeof diagReport>("/api/v7/admin/email/diagnose", { domain: "mail.xtenrore.com", send_test: true, test_recipient: user.email });
                        setDiagReport(rep);
                        notify(rep?.test_send?.ok ? "success" : "error", rep?.test_send?.ok ? `Live diagnostic email sent via ${rep.test_send.provider_type}!` : rep?.test_send?.error || "Test send failed.");
                      } catch (err) {
                        notify("error", err instanceof Error ? err.message : "Live diagnostic email failed.");
                      } finally {
                        setDiagnosingEmail(false);
                      }
                    }}
                  >
                    <Send01 className="size-4" aria-hidden="true" />
                    {diagnosingEmail ? "Sending..." : "Send Live Test Mail"}
                  </Button>
                </div>
              </div>

              {diagReport ? (
                <div className="mt-4 grid gap-4 sm:grid-cols-2">
                  <div className="space-y-1.5 rounded-xl border border-[#1d2d47] bg-[#0a1222] p-3.5 text-xs">
                    <div className="font-mono font-semibold text-[#38bdf8]">PORT PROBES</div>
                    {diagReport.ports.map((p) => (
                      <div key={`${p.label}-${p.port}`} className="flex items-center justify-between">
                        <span>{p.label} (:{p.port})</span>
                        <Badge tone={p.open ? "success" : "danger"}>{p.open ? "OPEN" : "BLOCKED"}</Badge>
                      </div>
                    ))}
                  </div>
                  <div className="space-y-1.5 rounded-xl border border-[#1d2d47] bg-[#0a1222] p-3.5 text-xs">
                    <div className="font-mono font-semibold text-[#38bdf8]">DNS STATUS ({diagReport.dns.domain})</div>
                    <div className="flex justify-between">
                      <span>Root iCloud Mail MX Untouched</span>
                      <Badge tone={diagReport.dns.root_mx_untouched ? "success" : "warning"}>
                        {diagReport.dns.root_mx_untouched ? "VERIFIED SAFE" : "CHECK"}
                      </Badge>
                    </div>
                    <div className="flex justify-between">
                      <span>Resend DKIM TXT</span>
                      <Badge tone={(diagReport.dns.records.resend_dkim || []).length > 0 ? "success" : "warning"}>
                        {(diagReport.dns.records.resend_dkim || []).length > 0 ? "PRESENT" : "MISSING"}
                      </Badge>
                    </div>
                    <div className="flex justify-between">
                      <span>SPF (`send.mail...`)</span>
                      <Badge tone={(diagReport.dns.records.send_spf || []).length > 0 ? "success" : "warning"}>
                        {(diagReport.dns.records.send_spf || []).length > 0 ? "PRESENT" : "MISSING"}
                      </Badge>
                    </div>
                  </div>
                </div>
              ) : null}
            </Card>

            <div className="grid gap-6 lg:grid-cols-12">
              <Card className="min-w-0 space-y-3 lg:col-span-5">
                <h3 className="font-display text-base font-bold">Add Global Failover Email Provider</h3>
                <select className={inputCls} value={epType} onChange={(e) => setEpType(e.target.value as typeof epType)}>
                  <option value="resend">Resend API (443)</option>
                  <option value="brevo">Brevo API (300/day Free)</option>
                  <option value="custom_smtp">Custom SMTP (587 / 465 / 2525)</option>
                  <option value="local_smtp">Local Postfix SMTP</option>
                </select>
                <input className={inputCls} value={epName} onChange={(e) => setEpName(e.target.value)} placeholder="Provider label" />
                <input className={inputCls} value={epFrom} onChange={(e) => setEpFrom(e.target.value)} placeholder="From email" />
                {epType === "custom_smtp" ? (
                  <div className="grid grid-cols-3 gap-2">
                    <input className={`${inputCls} col-span-2`} value={epHost} onChange={(e) => setEpHost(e.target.value)} placeholder="smtp.provider.com" />
                    <input className={inputCls} value={epPort} onChange={(e) => setEpPort(e.target.value)} placeholder="587" />
                  </div>
                ) : null}
                <input className={inputCls} type="password" value={epSecret} onChange={(e) => setEpSecret(e.target.value)} placeholder="API Key or SMTP Password (AES-GCM encrypted)" />
                <Button
                  className="w-full"
                  disabled={addingProvider}
                  onClick={async () => {
                    if (!epName.trim()) {
                      notify("error", "Enter a provider label before saving.");
                      return;
                    }
                    if (!epFrom.trim() || !epFrom.includes("@")) {
                      notify("error", "Enter a valid From Email address.");
                      return;
                    }
                    const portNum = parseInt(epPort || "587", 10);
                    if (epType === "custom_smtp") {
                      if (!epHost.trim()) {
                        notify("error", "Enter an SMTP host for Custom SMTP.");
                        return;
                      }
                      if (Number.isNaN(portNum) || portNum < 1 || portNum > 65535) {
                        notify("error", "Enter a valid SMTP port (e.g. 587, 465, or 2525).");
                        return;
                      }
                    }
                    setAddingProvider(true);
                    try {
                      await apiPost("/api/v7/admin/email-providers", {
                        name: epName.trim(),
                        provider_type: epType,
                        from_email: epFrom.trim(),
                        config: epType === "custom_smtp" ? { host: epHost.trim(), port: portNum, starttls: portNum !== 465 } : {},
                        secrets: epSecret ? (epType === "custom_smtp" ? { password: epSecret } : { api_key: epSecret }) : {},
                      });
                      setEpSecret("");
                      notify("success", `Global email provider "${epName.trim()}" added.`);
                      await loadCore();
                    } catch (err) {
                      notify("error", err instanceof Error ? err.message : "Could not add email provider.");
                    } finally {
                      setAddingProvider(false);
                    }
                  }}
                >
                  <Plus className="size-4" aria-hidden="true" />
                  {addingProvider ? "Adding Provider..." : "Add Provider to Failover Pool"}
                </Button>
              </Card>

              <Card className="min-w-0 lg:col-span-7">
                <h3 className="font-display text-base font-bold">Configured Global Providers ({emailProviders.length})</h3>
                <div className="mt-3 space-y-2 text-xs">
                  {emailProviders.map((p) => (
                    <div key={p.id} className="flex items-center justify-between gap-2 rounded-xl border border-[#1d2d47] bg-[#0a1222] px-3.5 py-2.5">
                      <div className="min-w-0">
                        <div className="font-semibold text-[#eef4fb]">{p.name} <Badge tone="brand">{p.provider_type}</Badge></div>
                        <div className="truncate text-[#8ea7c4]">{p.from_email} · Sent today: {p.sent_today}{p.daily_limit ? `/${p.daily_limit}` : ""}</div>
                      </div>
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={busyActionId === `ep-del-${p.id}`}
                        aria-label={`Delete global email provider ${p.name}`}
                        onClick={async () => {
                          setBusyActionId(`ep-del-${p.id}`);
                          try {
                            await apiDelete(`/api/v7/admin/email-providers/${p.id}`);
                            notify("success", `Removed global provider "${p.name}".`);
                            await loadCore();
                          } catch (err) {
                            notify("error", err instanceof Error ? err.message : "Could not remove email provider.");
                          } finally {
                            setBusyActionId(null);
                          }
                        }}
                      >
                        <Trash01 className="size-3.5 text-rose-400" aria-hidden="true" />
                      </Button>
                    </div>
                  ))}
                </div>

                <h4 className="mt-5 font-display text-sm font-bold">Recent Email Logs</h4>
                <div className="mt-2 max-h-56 space-y-1.5 overflow-y-auto text-xs">
                  {emailLogs.map((l) => (
                    <div key={l.id} className="flex items-center justify-between rounded-lg border border-[#192840] bg-[#0a1222] px-3 py-1.5">
                      <span className="truncate">{l.recipient_email} · {l.purpose}</span>
                      <Badge tone={l.status === "sent" ? "success" : l.status === "queued" ? "warning" : "danger"}>{l.status}</Badge>
                    </div>
                  ))}
                </div>
              </Card>
            </div>
          </div>
        ) : null}

        {/* TAB 6: FLIGHT OPS, PREDICTION LAB & UNIFIED AUDIT LOG */}
        {tab === "ops" ? (
          <div className="space-y-6">
            <Card>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className="font-display text-lg font-bold">Daily Summaries &amp; Flight Operations</h2>
                  <p className="text-xs text-[#9cb3cc]">Trigger due daily summaries, inspect Prediction Lab triage queue, and review ADS-B providers.</p>
                </div>
                <Button
                  size="sm"
                  disabled={runningSummaries}
                  onClick={async () => {
                    setRunningSummaries(true);
                    try {
                      const r = await apiPost<{ processed: number }>("/api/v7/admin/summaries/run-due");
                      notify("success", `Processed ${r.processed} due daily summary job(s).`);
                      await loadCore();
                    } catch (err) {
                      notify("error", err instanceof Error ? err.message : "Could not run due summaries.");
                    } finally {
                      setRunningSummaries(false);
                    }
                  }}
                >
                  {runningSummaries ? "Running..." : "Run Due Summaries Now"}
                </Button>
              </div>
              {providersStatus ? (
                <div className="mt-4 rounded-xl border border-[#1d2d47] bg-[#0a1222] p-3 font-mono text-xs text-[#9cb3cc]">
                  OpenSky Keys Configured: {(providersStatus.opensky_keys as { total_keys?: number })?.total_keys ?? 0} · Prediction Lab Open Issues: {triageQueue.length}
                </div>
              ) : null}
            </Card>

            <Card>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <h3 className="font-display text-base font-bold">Unified Audit Trail</h3>
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    void filterAudit(auditSearch);
                  }}
                  className="flex gap-2"
                >
                  <input
                    value={auditSearch}
                    onChange={(e) => setAuditSearch(e.target.value)}
                    placeholder="Filter action, actor, target..."
                    className="rounded-xl border border-[#233654] bg-[#091121] px-3 py-1.5 text-xs text-[#eef4fb]"
                  />
                  <Button type="submit" size="sm" variant="secondary">Filter</Button>
                </form>
              </div>
              <div className="max-h-80 space-y-1.5 overflow-y-auto text-xs">
                {auditLogs.map((a) => (
                  <div key={a.id} className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[#192840] bg-[#0a1222] px-3 py-2 font-mono">
                    <div>
                      <span className="text-[#38bdf8]">{a.action}</span>{" "}
                      <span className="text-[#eef4fb]">by {a.actor_label || "system"}</span>{" "}
                      <span className="text-[#8ea7c4]">({a.target_type}:{a.target_id.slice(0, 10)})</span>
                    </div>
                    <span className="text-[#7e98b6]">{a.created_at}</span>
                  </div>
                ))}
              </div>
            </Card>
          </div>
        ) : null}
      </div>

      {/* User Inspector Native Dialog */}
      <NativeDialog
        open={inspectData !== null}
        onClose={() => {
          setInspectData(null);
          setInspectorFeedback(null);
        }}
        title="User Inspector"
        subtitle="Complete account, devices, profiles, sessions, and legacy Telegram snapshot."
      >
        {inspectData ? (
          <div className="space-y-4 text-xs">
            {inspectorFeedback ? (
              <div
                role={inspectorFeedback.tone === "error" ? "alert" : "status"}
                className={`flex items-center gap-2 rounded-xl border px-3.5 py-2.5 text-xs ${
                  inspectorFeedback.tone === "success"
                    ? "border-emerald-400/45 bg-emerald-500/12 text-emerald-200"
                    : "border-rose-400/45 bg-rose-500/12 text-rose-200"
                }`}
              >
                {inspectorFeedback.tone === "success" ? (
                  <CheckCircle className="size-4 shrink-0 text-emerald-400" aria-hidden="true" />
                ) : (
                  <AlertTriangle className="size-4 shrink-0 text-rose-400" aria-hidden="true" />
                )}
                <span>{inspectorFeedback.text}</span>
              </div>
            ) : null}
            <pre className="max-h-96 overflow-auto rounded-xl border border-[#1d2d47] bg-[#070d1a] p-3 font-mono text-[11px] text-[#bfd0e4]">
              {JSON.stringify(inspectData, null, 2)}
            </pre>
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={busyActionId === "insp-summary"}
                onClick={async () => {
                  setBusyActionId("insp-summary");
                  setInspectorFeedback(null);
                  try {
                    const uid = (inspectData.user as { id: string }).id;
                    await apiPost(`/api/v7/admin/users/${uid}/run-summary`);
                    const msg = "Triggered instant daily summary for user.";
                    setInspectorFeedback({ tone: "success", text: msg });
                    notify("success", msg);
                  } catch (err) {
                    const msg = err instanceof Error ? err.message : "Could not trigger user summary.";
                    setInspectorFeedback({ tone: "error", text: msg });
                    notify("error", msg);
                  } finally {
                    setBusyActionId(null);
                  }
                }}
              >
                {busyActionId === "insp-summary" ? "Triggering..." : "Run Daily Summary Now"}
              </Button>
              <Button
                size="sm"
                variant="danger"
                disabled={busyActionId === "insp-revoke"}
                onClick={async () => {
                  setBusyActionId("insp-revoke");
                  setInspectorFeedback(null);
                  try {
                    const uid = (inspectData.user as { id: string }).id;
                    await apiPost(`/api/v7/admin/users/${uid}/revoke-sessions`);
                    const msg = "All active sessions revoked for user.";
                    setInspectorFeedback({ tone: "success", text: msg });
                    notify("success", msg);
                  } catch (err) {
                    const msg = err instanceof Error ? err.message : "Could not revoke sessions.";
                    setInspectorFeedback({ tone: "error", text: msg });
                    notify("error", msg);
                  } finally {
                    setBusyActionId(null);
                  }
                }}
              >
                {busyActionId === "insp-revoke" ? "Revoking..." : "Revoke All Sessions"}
              </Button>
            </div>
          </div>
        ) : null}
      </NativeDialog>
    </div>
  );
}
