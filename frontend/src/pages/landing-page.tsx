import React, { useEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import {
  ArrowRight,
  BellRinging01,
  ChevronLeft,
  ChevronRight,
  Compass03,
  FilterLines,
  Mail01,
  Plane,
  Server01,
  ShieldTick,
  Stars02,
  Trophy01,
} from "@untitledui/icons";
import { apiGet } from "@/utils/api-client";
import { useAuth } from "@/providers/auth-context";
import { Badge, Button } from "@/components/base/ui-primitives";
import "@/scrollcraft/scrollcraft.js";

interface LeaderboardSummary {
  total_hosters: number;
  online_nodes: number;
  total_aircraft_tracked: number;
  total_passes_detected: number;
  total_rare_passes: number;
  total_uptime_hours: number;
}

interface LeaderboardRow {
  rank: number;
  node_id: string;
  display_handle: string;
  station_name: string;
  region_label: string;
  receiver_type: string;
  app_version: string;
  is_online: boolean;
  score: number;
  uptime_hours: number;
  current_streak_days: number;
  total_aircraft_tracked: number;
  total_passes_detected: number;
  total_rare_passes: number;
}

interface ScrollCraftInstance {
  destroy: () => void;
  layout: () => void;
  read: () => void;
}

declare global {
  interface Window {
    ScrollCraft?: {
      mount: (root?: ParentNode) => ScrollCraftInstance;
      reduce: boolean;
      instances: ScrollCraftInstance[];
    };
  }
}

const CAPABILITY_CARDS = [
  {
    icon: BellRinging01,
    tag: "Native Web Push",
    title: "Direct to iPhone & Android Lock Screens",
    body: "Standard RFC 8291/8292 VAPID push directly through Apple & Google push servers with an interactive browser setup guide.",
  },
  {
    icon: FilterLines,
    tag: "Custom Alert Filters",
    title: "Choose Exactly Which Planes Alert You",
    body: "Pick Military, Heavy Airliners, Cargo, Business Jets, Helicopters, Government, or custom ICAO types and altitude bounds per profile.",
  },
  {
    icon: Stars02,
    tag: "AI Daily Summary",
    title: "Your Rarest Planes at 08:00 Local Time",
    body: "Set your own rarity presets, pinned ICAO types, and timezone. Get an AI-written spotting recap by push and email.",
  },
  {
    icon: Server01,
    tag: "Zero Port Forwarding",
    title: "LAN 0.0.0.0 + Outbound Cloud Relay",
    body: "Run on a Raspberry Pi on your LAN and pair with a 6-digit code to manage remotely and fire HTTPS mobile push anywhere.",
  },
  {
    icon: Mail01,
    tag: "Expandable Email Pool",
    title: "Provided Free Mail or Your Own SMTP",
    body: "Use our subdomain Resend relay or plug in Custom SMTP (587/465/2525) & Brevo with AES-256-GCM encrypted SQL secrets.",
  },
  {
    icon: Compass03,
    tag: "Deterministic 3D CPA",
    title: "Route Oracle & Terrain Line-of-Sight",
    body: "Every alert is qualified by deterministic 3D trajectory physics, historical route branching, and 90m DEM horizon clearance — never AI guesswork.",
  },
];

export function LandingPage() {
  const { user, config } = useAuth();
  const location = useLocation();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const heroActRef = useRef<HTMLElement | null>(null);
  const panViewportRef = useRef<HTMLDivElement | null>(null);
  const scRef = useRef<ScrollCraftInstance | null>(null);
  const lastProgressRef = useRef<number>(0.18);
  const sweepRef = useRef<SVGGElement | null>(null);
  const planeDotRef = useRef<SVGGElement | null>(null);
  const progressTextRef = useRef<SVGTextElement | null>(null);
  const etaTextRef = useRef<HTMLDivElement | null>(null);
  const cpaTextRef = useRef<HTMLDivElement | null>(null);
  const elevTextRef = useRef<HTMLSpanElement | null>(null);

  const [sort, setSort] = useState<"score" | "rare_passes" | "passes" | "uptime">("score");
  const [summary, setSummary] = useState<LeaderboardSummary>({
    total_hosters: 0,
    online_nodes: 0,
    total_aircraft_tracked: 0,
    total_passes_detected: 0,
    total_rare_passes: 0,
    total_uptime_hours: 0,
  });
  const [leaders, setLeaders] = useState<LeaderboardRow[]>([]);
  const [loadingLb, setLoadingLb] = useState(true);
  const [motionPaused, setMotionPaused] = useState(false);

  // Mount official ScrollCraft runtime & drive hero radar via direct DOM refs (ZERO full-page React re-renders!)
  useEffect(() => {
    const el = rootRef.current;
    if (!el) return;

    const sc = window.ScrollCraft?.mount(el) ?? null;
    scRef.current = sc;

    const paintRadar = (val: number) => {
      const px = 48 + val * 264;
      const py = 236 - Math.sin(val * Math.PI) * 92 - val * 98;
      const deg = (val * 310 + 35) % 360;
      const eta = Math.max(0, Math.round((1 - val) * 240));
      const cpa = (1.1 + Math.abs(0.55 - val) * 9.8).toFixed(1);
      const elev = Math.round(14 + Math.sin(val * Math.PI) * 58);

      if (sweepRef.current) sweepRef.current.setAttribute("transform", `rotate(${deg.toFixed(1)} 180 140)`);
      if (planeDotRef.current) planeDotRef.current.setAttribute("transform", `translate(${px.toFixed(1)} ${py.toFixed(1)})`);
      if (progressTextRef.current) progressTextRef.current.textContent = `CORRIDOR PROGRESS ${Math.round(val * 100)}%`;
      if (etaTextRef.current) etaTextRef.current.textContent = `${Math.floor(eta / 60)}:${String(eta % 60).padStart(2, "0")}`;
      if (cpaTextRef.current) cpaTextRef.current.textContent = `${cpa} km`;
      if (elevTextRef.current) elevTextRef.current.textContent = `${elev}°`;
    };
    paintRadar(lastProgressRef.current);

    let rafId = 0;
    let lastTs = performance.now();

    const syncRadar = (now: number) => {
      const dt = Math.min(0.1, (now - lastTs) / 1000);
      lastTs = now;

      if (!motionPaused && heroActRef.current) {
        const isDesktopPinned = window.innerWidth >= 1024 && window.innerHeight >= 680;
        let next = lastProgressRef.current;
        if (isDesktopPinned) {
          // Only update while hero act is still in/near viewport (skip work when scrolled into Act 2/3)
          if (window.scrollY < window.innerHeight * 2.2) {
            const rawStr = heroActRef.current.style.getPropertyValue("--sc-p");
            const parsed = parseFloat(rawStr);
            if (!Number.isNaN(parsed)) {
              next = Math.max(0, Math.min(1, parsed));
            }
          }
        } else if (!window.ScrollCraft?.reduce && window.scrollY < window.innerHeight * 1.4) {
          next = (lastProgressRef.current + dt * 0.11) % 1;
        }
        if (Math.abs(next - lastProgressRef.current) >= 0.002) {
          lastProgressRef.current = next;
          paintRadar(next);
        }
      }
      rafId = requestAnimationFrame(syncRadar);
    };

    rafId = requestAnimationFrame(syncRadar);
    return () => {
      cancelAnimationFrame(rafId);
      sc?.destroy();
      scRef.current = null;
    };
  }, [motionPaused]);

  // Recalculate ScrollCraft act coordinates whenever async leaderboard height changes
  useEffect(() => {
    if (!loadingLb) {
      scRef.current?.layout();
    }
  }, [loadingLb, leaders.length]);

  // Smoothly jump to hash targets (e.g. /#leaderboard) after SPA route navigation
  useEffect(() => {
    if (!location.hash) return;
    const id = location.hash.replace(/^#/, "");
    const timer = window.setTimeout(() => {
      const target = document.getElementById(id);
      if (target) {
        target.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }, 80);
    return () => window.clearTimeout(timer);
  }, [location.hash]);

  useEffect(() => {
    let active = true;
    setLoadingLb(true);
    apiGet<{ summary: LeaderboardSummary; leaders: LeaderboardRow[] }>(
      `/api/v7/leaderboard?sort=${sort}&limit=25`
    )
      .then((res) => {
        if (!active) return;
        setSummary(res.summary);
        setLeaders(res.leaders || []);
      })
      .catch(() => {})
      .finally(() => {
        if (active) setLoadingLb(false);
      });
    return () => {
      active = false;
    };
  }, [sort]);

  const scrollPanViewport = (dir: -1 | 1) => {
    const vp = panViewportRef.current;
    if (!vp) return;
    vp.scrollBy({ left: dir * 340, behavior: "smooth" });
  };

  // Initial static telemetry values (subsequent scroll frames update via direct DOM refs)
  const p = 0.18;
  const planeX = 48 + p * 264;
  const planeY = 236 - Math.sin(p * Math.PI) * 92 - p * 98;
  const sweepDeg = (p * 310 + 35) % 360;
  const etaSeconds = Math.max(0, Math.round((1 - p) * 240));
  const cpaKm = (1.1 + Math.abs(0.55 - p) * 9.8).toFixed(1);
  const elevDeg = Math.round(14 + Math.sin(p * Math.PI) * 58);

  return (
    <div ref={rootRef} className="min-h-screen bg-[#080d18] text-[#eef4fb]">
      {/* ScrollCraft top scroll progress indicator */}
      <div data-sc-progress aria-hidden="true" />

      {/* Compact Sticky Top Navigation (64px) */}
      <header className="sticky top-0 z-40 h-16 border-b border-[#1b2940]/80 bg-[#080d18]/90 backdrop-blur-md">
        <div className="mx-auto flex h-full max-w-7xl items-center justify-between px-5 sm:px-8">
          <Link to="/" className="flex items-center gap-2.5 text-[#eef4fb] no-underline">
            <span className="flex size-8 items-center justify-center rounded-lg border border-[#243c5e] bg-[#0f1c31]">
              <Plane className="size-4 text-[#38bdf8]" aria-hidden="true" />
            </span>
            <span className="font-display text-base font-bold tracking-tight">Plane Alerts</span>
            <Badge tone="brand" className="hidden sm:inline-flex">
              v{config?.version || "7.2"}
            </Badge>
          </Link>

          <nav className="hidden items-center gap-6 text-sm text-[#9cb3cc] md:flex">
            <a href="#telemetry-rail" className="hover:text-[#eef4fb] transition-colors">
              Capabilities
            </a>
            <a href="#leaderboard" className="hover:text-[#eef4fb] transition-colors">
              Local Hosters Leaderboard
            </a>
            <a href="#self-host" className="hover:text-[#eef4fb] transition-colors">
              Self-Host (0.0.0.0)
            </a>
          </nav>

          <div className="flex items-center gap-2.5">
            {user ? (
              <>
                {user.role === "owner" || user.role === "admin" ? (
                  <Link to="/admin-v7">
                    <Button variant="secondary" size="sm">
                      <ShieldTick className="size-4" aria-hidden="true" />
                      Admin
                    </Button>
                  </Link>
                ) : null}
                <Link to="/app">
                  <Button size="sm">
                    Open App
                    <ArrowRight className="size-4" aria-hidden="true" />
                  </Button>
                </Link>
              </>
            ) : (
              <>
                <Link to="/auth">
                  <Button variant="ghost" size="sm">
                    Sign in
                  </Button>
                </Link>
                <Link to="/auth?mode=register">
                  <Button size="sm">
                    {config?.needs_initial_owner_setup ? "Owner Setup" : "Get Alerts"}
                    <ArrowRight className="size-4" aria-hidden="true" />
                  </Button>
                </Link>
              </>
            )}
          </div>
        </div>
      </header>

      {/* ACT 1 — ScrollCraft Pinned Hero + Scroll-Scrubbed Radar Approach Corridor */}
      <section
        ref={heroActRef}
        data-sc-act="pin"
        data-sc-span="1.6"
        data-sc-drift="#080d18"
        className="pa-sc-hero-grid relative border-b border-[#17243a]"
      >
        <div
          data-sc-stage
          className="pa-sc-stage mx-auto flex max-w-7xl flex-col justify-center px-5 py-10 sm:px-8 lg:grid lg:grid-cols-12 lg:items-center lg:gap-10 lg:py-8"
        >
          <div className="lg:col-span-6">
            <div className="mb-4 flex flex-wrap items-center gap-2">
              <Badge tone="brand">
                <BellRinging01 className="size-3.5" aria-hidden="true" />
                Native Android &amp; iPhone Push
              </Badge>
              <Badge tone={summary.online_nodes > 0 ? "success" : "neutral"}>
                <span className="pa-pulse-dot size-1.5 rounded-full bg-emerald-400" />
                {summary.online_nodes} Local Node{summary.online_nodes === 1 ? "" : "s"} Online
              </Badge>
            </div>

            <h1 className="font-display text-3xl font-extrabold leading-[1.06] tracking-[-0.03em] text-[#eef4fb] sm:text-5xl lg:text-[3.35rem]">
              Know what crosses your sky before it hits the horizon.
            </h1>

            <p className="mt-4 max-w-[54ch] text-base leading-relaxed text-[#a8bdd5]">
              Deterministic 3D ADS-B trajectory &amp; Route Oracle prediction, delivered straight to your
              iPhone or Android lock screen via native Web Push — plus custom per-profile plane filters
              and an AI-written daily briefing of the rarest aircraft that passed overhead.
            </p>

            <div className="mt-6 flex flex-wrap items-center gap-3">
              <Link to={user ? "/app" : "/auth?mode=register"}>
                <Button size="lg">
                  {user ? "Launch Flight Dashboard" : config?.needs_initial_owner_setup ? "Complete Owner Setup" : "Create Free Account"}
                  <ArrowRight className="size-4" aria-hidden="true" />
                </Button>
              </Link>
              <a href="#leaderboard">
                <Button variant="secondary" size="lg">
                  <Trophy01 className="size-4 text-[#38bdf8]" aria-hidden="true" />
                  Top Local Hosters
                </Button>
              </a>
            </div>

            {/* Real live stats bar */}
            <div className="mt-8 grid max-w-lg grid-cols-3 gap-5 border-t border-[#1c2b43] pt-5">
              <div>
                <div className="font-mono text-2xl font-semibold text-[#eef4fb]">
                  {summary.total_hosters.toLocaleString()}
                </div>
                <div className="mt-0.5 text-xs text-[#8ea7c4]">Community Stations</div>
              </div>
              <div>
                <div className="font-mono text-2xl font-semibold text-[#eef4fb]">
                  {summary.total_passes_detected.toLocaleString()}
                </div>
                <div className="mt-0.5 text-xs text-[#8ea7c4]">Verified Passes</div>
              </div>
              <div>
                <div className="font-mono text-2xl font-semibold text-[#38bdf8]">
                  {summary.total_rare_passes.toLocaleString()}
                </div>
                <div className="mt-0.5 text-xs text-[#8ea7c4]">Rare Catches</div>
              </div>
            </div>
          </div>

          {/* SIGNATURE MOVE: Scroll-Scrubbed Overhead CPA & Route Branching Telemetry Scope */}
          <div className="mt-8 lg:col-span-6 lg:mt-0">
            <div
              data-sc-tilt="4"
              data-sc-spotlight
              className="relative overflow-hidden rounded-2xl border border-[#223654] bg-[#0b1324] p-4 shadow-2xl sm:p-5"
            >
              <div className="flex items-center justify-between gap-3 border-b border-[#1b2c46] pb-3">
                <div className="flex items-center gap-2">
                  <Compass03 className="size-4 text-[#38bdf8]" aria-hidden="true" />
                  <span className="font-mono text-xs font-semibold uppercase tracking-wider text-[#cfe1f5]">
                    CPA Approach Corridor · Scroll-Synced
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => setMotionPaused((v) => !v)}
                  className="rounded-md border border-[#243958] bg-[#101c33] px-2.5 py-1 font-mono text-[11px] text-[#9cb3cc] hover:text-[#eef4fb] cursor-pointer"
                >
                  {motionPaused ? "Resume" : "Pause"}
                </button>
              </div>

              <div className="mt-4 grid gap-4 sm:grid-cols-12 sm:items-center">
                <div className="sm:col-span-7">
                  <svg
                    viewBox="0 0 360 280"
                    className="w-full rounded-xl border border-[#192942] bg-[#070d1a]"
                    role="img"
                    aria-label="Live overhead radar approach trajectory diagram"
                  >
                    <circle cx="180" cy="140" r="112" fill="none" stroke="#182a45" strokeWidth="1" />
                    <circle cx="180" cy="140" r="74" fill="none" stroke="#1d3557" strokeWidth="1" strokeDasharray="4 4" />
                    <circle cx="180" cy="140" r="36" fill="none" stroke="#38bdf8" strokeOpacity="0.45" strokeWidth="1.2" />
                    <line x1="180" y1="18" x2="180" y2="262" stroke="#16253d" strokeWidth="1" />
                    <line x1="40" y1="140" x2="320" y2="140" stroke="#16253d" strokeWidth="1" />
                    <g ref={sweepRef} transform={`rotate(${sweepDeg} 180 140)`}>
                      <line x1="180" y1="140" x2="180" y2="28" stroke="#38bdf8" strokeOpacity="0.5" strokeWidth="1.5" />
                    </g>
                    <path
                      d="M 48 236 Q 170 72 312 138"
                      fill="none"
                      stroke="#38bdf8"
                      strokeWidth="2"
                      strokeDasharray="5 4"
                      strokeOpacity="0.7"
                    />
                    <circle cx="180" cy="140" r="4.5" fill="#eef4fb" />
                    <g ref={planeDotRef} transform={`translate(${planeX} ${planeY})`}>
                      <circle r="10" fill="#38bdf8" fillOpacity="0.18" />
                      <circle r="4.5" fill="#38bdf8" />
                    </g>
                    <text x="14" y="24" fill="#7d98b6" fontSize="10" fontFamily="JetBrains Mono, monospace">
                      15 KM RADIUS · TERRAIN LOS CLEAR
                    </text>
                    <text ref={progressTextRef} x="14" y="266" fill="#38bdf8" fontSize="10" fontFamily="JetBrains Mono, monospace">
                      {`CORRIDOR PROGRESS ${Math.round(p * 100)}%`}
                    </text>
                  </svg>
                </div>

                <div className="space-y-2.5 sm:col-span-5">
                  <div className="rounded-xl border border-[#1d2f4b] bg-[#0e1a2f] p-3">
                    <div className="flex items-center justify-between">
                      <span className="font-mono text-xs text-[#8ea7c4]">SAMPLE CATCH</span>
                      <Badge tone="brand">96 / 100</Badge>
                    </div>
                    <div className="mt-1 font-display text-lg font-bold text-[#eef4fb]">ADB345F · A124</div>
                    <div className="text-xs text-[#9cb3cc]">Antonov An-124 · Rare Heavy</div>
                  </div>

                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="rounded-xl border border-[#1c2d48] bg-[#0d172a] p-2.5">
                      <div className="font-mono text-[10px] uppercase text-[#8ea7c4]">ETA</div>
                      <div ref={etaTextRef} className="mt-0.5 font-mono text-base font-semibold text-[#eef4fb]">
                        {Math.floor(etaSeconds / 60)}:{String(etaSeconds % 60).padStart(2, "0")}
                      </div>
                    </div>
                    <div className="rounded-xl border border-[#1c2d48] bg-[#0d172a] p-2.5">
                      <div className="font-mono text-[10px] uppercase text-[#8ea7c4]">CPA</div>
                      <div ref={cpaTextRef} className="mt-0.5 font-mono text-base font-semibold text-[#38bdf8]">
                        {cpaKm} km
                      </div>
                    </div>
                  </div>

                  <div className="rounded-xl border border-[#1c2d48] bg-[#0d172a] p-2.5">
                    <div className="flex items-center justify-between text-xs">
                      <span className="text-[#8ea7c4]">Max Elevation</span>
                      <span ref={elevTextRef} className="font-mono font-semibold text-[#eef4fb]">{elevDeg}°</span>
                    </div>
                    <div className="mt-1.5 flex items-center justify-between text-xs">
                      <span className="text-[#8ea7c4]">Push Channel</span>
                      <span className="font-mono text-emerald-300">iOS PWA · Android</span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* ACT 2 — Full-Bleed ScrollCraft Horizontal Pan Rail (scroll-driven on desktop, swipeable on mobile) */}
      <section
        id="telemetry-rail"
        data-sc-act="pan"
        data-sc-span="2.0"
        data-sc-drift="#0a1120"
        className="border-b border-[#17243a]"
      >
        <div
          data-sc-stage
          className="pa-sc-stage flex flex-col justify-center py-14 lg:py-10"
        >
          <div className="mx-auto mb-7 flex w-full max-w-7xl items-end justify-between gap-4 px-5 sm:px-8">
            <div className="max-w-2xl">
              <div className="font-mono text-xs font-semibold uppercase tracking-widest text-[#38bdf8]">
                Built for Real Spotters
              </div>
              <h2 className="mt-2 font-display text-3xl font-bold tracking-tight text-[#eef4fb] sm:text-4xl">
                Zero Telegram required. Zero router port forwarding.
              </h2>
            </div>

            {/* Mobile / swipe helper controls (hidden on desktop where vertical scroll pans the rail) */}
            <div className="flex items-center gap-2 lg:hidden">
              <button
                type="button"
                aria-label="Scroll capabilities left"
                onClick={() => scrollPanViewport(-1)}
                className="flex size-9 items-center justify-center rounded-lg border border-[#243958] bg-[#101c33] text-[#cfe1f5] hover:border-[#38bdf8] cursor-pointer"
              >
                <ChevronLeft className="size-4" aria-hidden="true" />
              </button>
              <button
                type="button"
                aria-label="Scroll capabilities right"
                onClick={() => scrollPanViewport(1)}
                className="flex size-9 items-center justify-center rounded-lg border border-[#243958] bg-[#101c33] text-[#cfe1f5] hover:border-[#38bdf8] cursor-pointer"
              >
                <ChevronRight className="size-4" aria-hidden="true" />
              </button>
            </div>
          </div>

          <div ref={panViewportRef} className="pa-sc-pan-viewport pa-scroll-x">
            <div data-sc-pan="0.02" className="pa-sc-pan-rail flex gap-5 will-change-transform [backface-visibility:hidden]">
              {CAPABILITY_CARDS.map((item) => {
                const Icon = item.icon;
                return (
                  <article
                    key={item.title}
                    className="w-[300px] shrink-0 rounded-2xl border border-[#1e2f4a] bg-[#0e182b] p-6 sm:w-[360px] [contain:layout_style_paint]"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="flex size-10 items-center justify-center rounded-xl border border-[#253b5e] bg-[#13223b]">
                        <Icon className="size-5 text-[#38bdf8]" aria-hidden="true" />
                      </span>
                      <Badge tone="neutral">{item.tag}</Badge>
                    </div>
                    <h3 className="mt-5 font-display text-xl font-bold text-[#eef4fb]">{item.title}</h3>
                    <p className="mt-2 text-sm leading-relaxed text-[#9cb3cc]">{item.body}</p>
                  </article>
                );
              })}
            </div>
          </div>
        </div>
      </section>

      {/* ACT 3 — ENGINEERED PEAK: Live Top Local Hosters Leaderboard */}
      <section
        id="leaderboard"
        data-sc-act="flow"
        data-sc-drift="#0b1324"
        className="mx-auto max-w-7xl px-5 py-20 sm:px-8"
      >
        <div className="flex flex-col justify-between gap-6 border-b border-[#1c2c46] pb-8 md:flex-row md:items-end">
          <div>
            <div className="inline-flex items-center gap-2 font-mono text-xs font-semibold uppercase tracking-widest text-[#38bdf8]">
              <Trophy01 className="size-4" aria-hidden="true" />
              Live Community Network
            </div>
            <h2 className="mt-2 font-display text-3xl font-extrabold tracking-tight text-[#eef4fb] sm:text-4xl">
              Top Local Hosters Leaderboard
            </h2>
            <p className="mt-2 max-w-[60ch] text-sm text-[#9cb3cc]">
              Opt-in rankings of self-hosted Plane Alerts nodes running on Raspberry Pis and home
              servers. Station coordinates and emails are never exposed.
            </p>
          </div>

          <div className="flex flex-wrap gap-2">
            {(
              [
                ["score", "Top Score"],
                ["rare_passes", "Rare Catches"],
                ["passes", "Total Passes"],
                ["uptime", "Uptime"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setSort(key)}
                className={`rounded-lg border px-3.5 py-2 text-xs font-semibold transition-colors cursor-pointer ${
                  sort === key
                    ? "border-[#38bdf8] bg-[#38bdf8]/15 text-[#eef4fb]"
                    : "border-[#1f314d] bg-[#0f182a] text-[#9cb3cc] hover:text-[#eef4fb]"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        {/* Network summary strip */}
        <div className="mt-6 grid grid-cols-2 gap-3 sm:grid-cols-4">
          {[
            { label: "Active Online Nodes", value: summary.online_nodes.toLocaleString() },
            { label: "Opted-In Hosters", value: summary.total_hosters.toLocaleString() },
            { label: "Aircraft Tracked", value: summary.total_aircraft_tracked.toLocaleString() },
            { label: "Combined Uptime (hrs)", value: summary.total_uptime_hours.toLocaleString() },
          ].map((stat) => (
            <div key={stat.label} className="rounded-xl border border-[#1b2b44] bg-[#0e172a] px-4 py-3.5">
              <div className="font-mono text-xl font-bold text-[#eef4fb]">{stat.value}</div>
              <div className="mt-0.5 text-xs text-[#8ea7c4]">{stat.label}</div>
            </div>
          ))}
        </div>

        {/* Ranked Leaderboard Table */}
        <div className="mt-6 overflow-hidden rounded-2xl border border-[#1e2f4a] bg-[#0d1628]">
          {loadingLb ? (
            <div className="p-10 text-center text-sm text-[#9cb3cc]">Loading live hoster rankings...</div>
          ) : leaders.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-6 py-14 text-center">
              <Server01 className="size-10 text-[#38bdf8]" aria-hidden="true" />
              <h3 className="mt-4 font-display text-xl font-bold text-[#eef4fb]">
                Claim Rank #1 on the v7 Network
              </h3>
              <p className="mt-2 max-w-md text-sm text-[#9cb3cc]">
                Install Plane Alerts v7 on a Raspberry Pi or home server, pair it with your 6-digit
                code, and your station appears here automatically in real time.
              </p>
              <Link to={user ? "/app?tab=nodes" : "/auth?mode=register"} className="mt-6">
                <Button>
                  Pair Your Local Node
                  <ArrowRight className="size-4" aria-hidden="true" />
                </Button>
              </Link>
            </div>
          ) : (
            <div className="pa-scroll-x overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead>
                  <tr className="border-b border-[#1c2d48] bg-[#101c33] font-mono text-[11px] uppercase tracking-wider text-[#8ea7c4]">
                    <th className="px-4 py-3">Rank</th>
                    <th className="px-4 py-3">Station</th>
                    <th className="px-4 py-3">Region &amp; Receiver</th>
                    <th className="px-4 py-3 text-right">Rare</th>
                    <th className="px-4 py-3 text-right">Passes</th>
                    <th className="px-4 py-3 text-right">Uptime</th>
                    <th className="px-4 py-3 text-right">Score</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#18263d]">
                  {leaders.map((row) => (
                    <tr key={row.node_id} className="hover:bg-[#132038]/60 transition-colors">
                      <td className="px-4 py-3.5 font-mono font-bold text-[#38bdf8]">#{row.rank}</td>
                      <td className="px-4 py-3.5">
                        <div className="flex items-center gap-2">
                          <span
                            className={`size-2 rounded-full ${
                              row.is_online ? "bg-emerald-400" : "bg-slate-600"
                            }`}
                          />
                          <span className="font-semibold text-[#eef4fb]">{row.display_handle}</span>
                        </div>
                        <div className="mt-0.5 text-xs text-[#8ea7c4]">{row.station_name}</div>
                      </td>
                      <td className="px-4 py-3.5">
                        <div className="text-xs text-[#c7d7ea]">{row.region_label}</div>
                        <Badge tone="neutral" className="mt-1">
                          {row.receiver_type}
                        </Badge>
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono font-semibold text-amber-300">
                        {row.total_rare_passes.toLocaleString()}
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono text-[#c7d7ea]">
                        {row.total_passes_detected.toLocaleString()}
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono text-[#9cb3cc]">
                        {row.uptime_hours}h · {row.current_streak_days}d
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono text-base font-bold text-[#eef4fb]">
                        {row.score.toLocaleString()}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>

      {/* ACT 4 — Split Close: Hosted vs Self-Host Community Installer */}
      <section id="self-host" className="border-t border-[#17243a] bg-[#0a101d] py-16">
        <div className="mx-auto grid max-w-7xl gap-6 px-5 sm:px-8 md:grid-cols-2">
          <div className="rounded-2xl border border-[#203351] bg-[#0f192d] p-7">
            <Badge tone="brand">Hosted Free · Cloudflare</Badge>
            <h3 className="mt-3 font-display text-2xl font-bold text-[#eef4fb]">
              Use Plane Alerts Cloud
            </h3>
            <p className="mt-2 text-sm leading-relaxed text-[#9cb3cc]">
              Sign up in seconds with 6-digit email verification, enable native iOS or Android Web
              Push with our step-by-step browser guide, pick which aircraft categories or ICAO types
              alert you, and receive daily rare-plane summaries at your chosen local time.
            </p>
            <Link to={user ? "/app" : "/auth?mode=register"} className="mt-6 inline-block">
              <Button>
                {user ? "Go to My Dashboard" : "Create Free Account"}
                <ArrowRight className="size-4" aria-hidden="true" />
              </Button>
            </Link>
          </div>

          <div className="rounded-2xl border border-[#1d2e49] bg-[#0d1526] p-7">
            <Badge tone="neutral">Community Self-Hoster · 0.0.0.0</Badge>
            <h3 className="mt-3 font-display text-2xl font-bold text-[#eef4fb]">
              Host on Raspberry Pi or Linux
            </h3>
            <p className="mt-2 text-sm leading-relaxed text-[#9cb3cc]">
              Binds automatically to <code className="font-mono text-[#38bdf8]">0.0.0.0:8000</code>{" "}
              with both terminal and browser setup. Keep it strictly LAN-only, or pair to{" "}
              <code className="font-mono text-[#eef4fb]">planealerts.xtenrore.com</code> over an
              outbound WebSocket relay with zero port forwarding.
            </p>
            <div className="mt-6 flex flex-wrap gap-3">
              <Link to={user ? "/app?tab=nodes" : "/auth"}>
                <Button variant="secondary">Pair Existing Node</Button>
              </Link>
              <a
                href="https://github.com/xtenrore/Plane-Alerts/releases/latest"
                target="_blank"
                rel="noreferrer"
              >
                <Button variant="ghost">Community Releases</Button>
              </a>
            </div>
          </div>
        </div>

        <footer className="mx-auto mt-12 flex max-w-7xl flex-wrap items-center justify-between gap-4 border-t border-[#18253a] px-5 pt-6 text-xs text-[#7d95b2] sm:px-8">
          <div>Plane Alerts v{config?.version || "7.2"} · Deterministic ADS-B Spotting Intelligence</div>
          <div>Legacy Telegram Bot: @PlaneSpotterXYZBot (Opt-in)</div>
        </footer>
      </section>
    </div>
  );
}
