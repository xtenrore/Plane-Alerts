import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { Bell, CircleUser, MapPin, Plane, Radio, Shield, SlidersHorizontal, Sparkles } from "lucide-react";
import { useAuth } from "@/lib/auth";
import { Button, Note, useNotify } from "@/ui/kit";
import { type NavItem, Shell } from "@/ui/Shell";
import { Wait } from "@/ui/Wait";
import { errText } from "@/lib/format";
import type { PlaneSeed, ProfilesRes } from "./types";
import { useResource } from "./useResource";
import { useFollow } from "./useFollow";
import { keepPush } from "./push";
import { Overview } from "./Overview";
import { Profiles } from "./Profiles";
import { Push } from "./Push";
import { SummaryTab } from "./SummaryTab";
import { Nodes } from "./Nodes";
import { Email } from "./Email";
import { Account } from "./Account";
import { Onboarding } from "./Onboarding";
import { PlaneInfo } from "./PlaneInfo";

type Tab = "overview" | "profiles" | "push" | "summary" | "nodes" | "email" | "account";
const TABS: NavItem<Tab>[] = [
  { id: "overview", label: "Overview", icon: Plane }, { id: "profiles", label: "Profiles", icon: MapPin }, { id: "push", label: "Alerts", icon: Bell }, { id: "summary", label: "Rarity", icon: Sparkles },
  { id: "nodes", label: "Stations", icon: Radio }, { id: "email", label: "Advanced", icon: SlidersHorizontal }, { id: "account", label: "Account", icon: CircleUser },
];
function tabOf(path: string, q: string | null): Tab {
  if (TABS.some((t) => t.id === q)) return q as Tab;
  if (path.startsWith("/summaries")) return "summary";
  const s = path.replace("/settings/", "");
  return ({ rarity: "summary", summary: "summary", profiles: "profiles", location: "profiles", push: "push", telegram: "push", nodes: "nodes", email: "email", smtp: "email", advanced: "email", api: "email", account: "account" } as Record<string, Tab>)[s] ?? "overview";
}
const n = (v: string | null) => (v === null || v === "" || Number.isNaN(Number(v)) ? null : Number(v));

export function Dashboard() {
  const notify = useNotify(), leaving = useRef(false), { user, loading, logout, refresh, connectedPushDevices } = useAuth(), nav = useNavigate(), loc = useLocation(), [q, setQ] = useSearchParams();
  const [plane, setPlane] = useState<PlaneSeed | null>(null), [ob, setOb] = useState(false), dirty = useRef(false);
  const onDirty = useCallback((d: boolean) => { dirty.current = d; }, []);
  const items = TABS;
  const want = tabOf(loc.pathname, q.get("tab")), tab: Tab = items.some((i) => i.id === want) ? want : "overview";
  const prof = useResource<ProfilesRes>(user ? "/api/v7/me/profiles" : null);
  const active = prof.data?.profiles.find((p) => p.is_active);
  const start = useResource<{ needs_onboarding: boolean }>(user ? "/api/v7/me/onboarding" : null);
  useFollow(active, () => void prof.reload());

  const known = useRef(false); if (user) known.current = true;
  useEffect(() => { if (!loading && !user && known.current && !leaving.current) notify("error", "You are signed out. Sign in to go on."); }, [loading, user, notify]);
  useEffect(() => { if (!loading && !user && !leaving.current) nav(`/auth?next=${encodeURIComponent(loc.pathname + loc.search)}`, { replace: true }); }, [loading, user, nav, loc.pathname, loc.search]);
  useEffect(() => { if (start.data?.needs_onboarding) setOb(true); }, [start.data]);
  useEffect(() => { if (user) keepPush().then((renewed) => { if (renewed) void refresh(); }).catch(() => { /* the Alerts page says what is wrong */ }); }, [user?.id]); // eslint-disable-line
  useEffect(() => { document.title = `${items.find((i) => i.id === tab)?.label} · Plane Alerts`; }, [tab, items]);
  useEffect(() => {
    if (q.get("plane") !== "1") return;
    const at = n(q.get("at")); // the time of the pass; "eta" only counts from when the message was sent
    setPlane({ pass_id: q.get("pass_id") || undefined, icao_hex: q.get("icao") || undefined, callsign: q.get("callsign") || undefined, aircraft_type: q.get("type") || undefined, registration: q.get("reg") || undefined, cpa_km: n(q.get("cpa")), altitude_ft: n(q.get("alt")), ground_speed_kt: n(q.get("gs")), at: at ? at * 1000 : null });
  }, [q]);
  useEffect(() => {
    if (!("serviceWorker" in navigator)) return;
    const f = (e: MessageEvent) => {
      if (e.data?.type !== "OPEN_PLANE_INFO") return;
      const d = e.data.data || {}; if (!d.icao_hex && !d.callsign && !d.pass_id) return;
      const { eta_seconds: _, passes_at, ...seed } = d; setPlane({ ...seed, at: passes_at ? passes_at * 1000 : null });
    };
    navigator.serviceWorker.addEventListener("message", f); return () => navigator.serviceWorker.removeEventListener("message", f);
  }, []);
  const go = (t: Tab) => { if (t === tab) return; if (dirty.current && !window.confirm("Leave without saving your changes?")) return; dirty.current = false; nav(t === "overview" ? "/app" : `/app?tab=${t}`); };
  const closePlane = () => { setPlane(null); if (q.get("plane")) { const x = new URLSearchParams(q); ["plane", "pass_id", "icao", "callsign", "type", "reg", "cpa", "alt", "gs", "eta", "at"].forEach((k) => x.delete(k)); setQ(x, { replace: true }); } };
  if (!user) return <Wait />;
  const hint = connectedPushDevices === 0 && prof.data?.profiles.length ? <Note tone="warn">No device receives alerts yet. <button type="button" style={{ textDecoration: "underline", fontWeight: 600 }} onClick={() => go("push")}>Turn on notifications</button></Note> : active && !active.notifications_enabled ? <Note>Alerts are off for {active.name}. The list below still works.</Note> : null;
  return (
    <Shell items={items} active={tab} onPick={go} who={user.display_name || user.username} onLogout={() => { leaving.current = true; logout().then(() => nav("/")).catch((e) => { leaving.current = false; notify("error", errText(e, "You could not be signed out.")); }); }} extra={<><Button size="sm" variant="bare" onClick={() => setOb(true)}>Run setup again</Button>{user.role !== "user" ? <Link className="btn line sm" to="/admin-v7"><Shield aria-hidden />Admin</Link> : null}</>}>
      {tab === "overview" ? <Overview key={active?.id} onOpen={setPlane} goProfiles={() => go("profiles")} notReady={hint} /> : null}
      {tab === "profiles" ? <Profiles data={prof.data} error={prof.error} loading={prof.loading} reload={prof.reload} onDirty={onDirty} /> : null}
      {tab === "push" ? <Push onChange={() => void refresh()} /> : null}
      {tab === "summary" ? <SummaryTab onDirty={onDirty} /> : null}
      {tab === "nodes" ? <Nodes /> : null}{tab === "email" ? <Email /> : null}{tab === "account" ? <Account /> : null}
      <PlaneInfo seed={plane} onClose={closePlane} />
      {ob && prof.data ? <Onboarding existing={active} onClose={() => setOb(false)} onDone={async () => { await prof.reload(); }} /> : null}
    </Shell>
  );
}
