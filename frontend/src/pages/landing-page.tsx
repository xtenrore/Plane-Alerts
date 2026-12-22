import React, { useEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import {
  ArrowRight,
  BellRinging01,
  Check,
  ChevronLeft,
  ChevronRight,
  Compass03,
  Copy01,
  FilterLines,
  Mail01,
  Plane,
  Server01,
  ShieldTick,
  Stars02,
  TerminalSquare,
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
    tag: "Web Push + Telegram",
    title: "Direct to iPhone & Android Lock Screens",
    body: "Use either the Web App (RFC 8291/8292 VAPID push) or Telegram (@PlaneSpotterXYZBot) with an animated device-detected install guide.",
  },
  {
    icon: Stars02,
    tag: "AI Profile Builder",
    title: "Describe Rules in Plain English",
    body: "Type rules like \"no B737s younger than 5y\" or mute Turkish Airlines on B738 only. Custom predicates appear cleanly as Custom Profiles.",
  },
  {
    icon: Compass03,
    tag: "Smart r = 15 km",
    title: "Corridor-Aware Live Location",
    body: "Watches a 15 km radius circle around you and only pulls GPS when a profile-matching aircraft is projected toward your zone.",
  },
  {
    icon: FilterLines,
    tag: "Solar & Cloud Gate",
    title: "Know Before You Look Up",
    body: "Built-in NOAA solar elevation & cloud checks let you suppress alerts after sunset/in overcast skies — or warn with a poor-conditions badge.",
  },
  {
    icon: Server01,
    tag: "Zero Port Forwarding",
    title: "LAN 0.0.0.0 + Outbound Cloud Relay",
    body: "Run on a Raspberry Pi or home server and pair with a 6-digit code to manage remotely with zero router changes.",
  },
  {
    icon: Mail01,
    tag: "AI Daily Summary",
    title: "Your Rarest Passes at 08:00 Local",
    body: "Custom rarity presets, pinned ICAO types, and morning summaries delivered by Web Push and email.",
  },
];

const CLI_LINES = [
  { prompt: "$", text: "plane-alerts watch --radius 15km --mode smart" },
  { prompt: "→", text: "Deterministic 3D CPA engine online · DEM LOS clear", accent: "text-emerald-300" },
  { prompt: "→", text: "Rule active: mute THY on B738 · skip B737 < 5y", accent: "text-[#c7bfff]" },
  { prompt: "✈", text: "ADB345F (A124) · CPA 1.2 km · ETA 02:14 · Rarity 96", accent: "text-[#38bdf8]" },
  { prompt: "✓", text: "Push delivered to iPhone PWA + @PlaneSpotterXYZBot", accent: "text-emerald-300" },
];

const API_CURL_EXAMPLE = `curl -s https://planealerts.xtenrore.com/api/v1/health`;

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
  const [cliStep, setCliStep] = useState(1);
  const [copiedCurl, setCopiedCurl] = useState(false);

  // Subtle animated CLI playback in Hero (respects reduced motion)
  useEffect(() => {
    if (window.ScrollCraft?.reduce || motionPaused) {
      setCliStep(CLI_LINES.length);
      return;
    }
    if (cliStep >= CLI_LINES.length) return;
    const timer = window.setTimeout(() => setCliStep((n) => n + 1), 650);
    return () => window.clearTimeout(timer);
  }, [cliStep, motionPaused]);

  // Mount ScrollCraft runtime & drive hero radar via direct DOM refs (zero full-page React re-renders)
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
          if (window.scrollY < window.innerHeight * 2.2) {
            const rawStr = heroActRef.current.style.getPropertyValue("--sc-p");
            const parsed = parseFloat(rawStr);
            if (!Number.isNaN(parsed)) next = Math.max(0, Math.min(1, parsed));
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

  useEffect(() => {
    if (!loadingLb) scRef.current?.layout();
  }, [loadingLb, leaders.length]);

  useEffect(() => {
    if (!location.hash) return;
    const id = location.hash.replace(/^#/, "");
    const timer = window.setTimeout(() => {
      document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" });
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
    panViewportRef.current?.scrollBy({ left: dir * 340, behavior: "smooth" });
  };

  const handleCopyCurl = () => {
    const fallbackCopy = () => {
      const ta = document.createElement("textarea");
      ta.value = API_CURL_EXAMPLE;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy");
        setCopiedCurl(true);
        window.setTimeout(() => setCopiedCurl(false), 1800);
      } catch {
        // ignore if blocked
      } finally {
        document.body.removeChild(ta);
      }
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard
        .writeText(API_CURL_EXAMPLE)
        .then(() => {
          setCopiedCurl(true);
          window.setTimeout(() => setCopiedCurl(false), 1800);
        })
        .catch(() => fallbackCopy());
    } else {
      fallbackCopy();
    }
  };

  const p = 0.18;
  const planeX = 48 + p * 264;
  const planeY = 236 - Math.sin(p * Math.PI) * 92 - p * 98;
  const sweepDeg = (p * 310 + 35) % 360;
  const etaSeconds = Math.max(0, Math.round((1 - p) * 240));
  const cpaKm = (1.1 + Math.abs(0.55 - p) * 9.8).toFixed(1);
  const elevDeg = Math.round(14 + Math.sin(p * Math.PI) * 58);

  return (
    <div ref={rootRef} className="min-h-screen bg-[#09090b] text-[#f4f4f8]">
      <div data-sc-progress aria-hidden="true" />

      {/* Sticky Top Navigation — Obsidian Glass (Jules / Gemini CLI style) */}
      <header className="sticky top-0 z-40 h-16 border-b border-[#232736]/85 bg-[#09090b]/85 backdrop-blur-xl">
        <div className="mx-auto flex h-full max-w-7xl items-center justify-between px-5 sm:px-8">
          <Link to="/" className="flex items-center gap-2.5 text-[#f4f4f8] no-underline">
            <span className="flex size-8 items-center justify-center rounded-lg border border-[#7c6cff]/45 bg-gradient-to-br from-[#7c6cff]/25 to-[#38bdf8]/20 shadow-[0_0_20px_-6px_rgba(124,108,255,0.65)]">
              <Plane className="size-4 text-[#c7bfff]" aria-hidden="true" />
            </span>
            <span className="font-display text-base font-bold tracking-tight">Plane Alerts</span>
            <Badge tone="brand" className="hidden sm:inline-flex font-mono">
              v{config?.version || "8.2"}
            </Badge>
          </Link>

          <nav className="hidden items-center gap-6 text-sm text-[#9aa3b8] md:flex">
            <a href="#telemetry-rail" className="transition-colors hover:text-[#f4f4f8]">
              Capabilities
            </a>
            <a href="#leaderboard" className="transition-colors hover:text-[#f4f4f8]">
              Leaderboard
            </a>
            <a href="#self-host" className="transition-colors hover:text-[#f4f4f8]">
              API &amp; Self-Host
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

      {/* ACT 1 — Jules / Gemini CLI Inspired Obsidian Hero with Animated CLI + Scroll-Synced Scope */}
      <section
        ref={heroActRef}
        data-sc-act="pin"
        data-sc-span="1.55"
        data-sc-drift="#09090b"
        className="pa-sc-hero-grid relative overflow-x-clip border-b border-[#1d202c]"
      >
        <div
          data-sc-stage
          className="pa-sc-stage mx-auto flex max-w-7xl flex-col justify-center px-5 py-10 sm:px-8 lg:grid lg:grid-cols-12 lg:items-center lg:gap-10 lg:py-8"
        >
          <div className="pa-fade-up min-w-0 lg:col-span-6">
            <div className="mb-4 flex flex-wrap items-center gap-2">
              <Badge tone="brand" className="font-mono">
                <TerminalSquare className="size-3.5" aria-hidden="true" />
                Web App · Telegram · Public API v1
              </Badge>
              <Badge tone={summary.online_nodes > 0 ? "success" : "neutral"}>
                <span className="pa-pulse-dot size-1.5 rounded-full bg-emerald-400" />
                {summary.total_rare_passes.toLocaleString()} Rare Catches Tracked
              </Badge>
            </div>

            <h1 className="pa-gradient-text font-display text-3xl font-extrabold leading-[1.05] tracking-[-0.035em] sm:text-5xl lg:text-[3.5rem]">
              Precision overhead plane alerts, engineered like a CLI.
            </h1>

            <p className="mt-4 max-w-[54ch] text-base leading-relaxed text-[#9aa3b8]">
              Deterministic 3D ADS-B trajectory &amp; Route Oracle alerts delivered straight to your
              iPhone, Android, desktop, or <span className="text-[#c7bfff]">@PlaneSpotterXYZBot</span> — with
              plain-English AI profiles, Smart <span className="font-mono text-[#f4f4f8]">r = 15 km</span> location,
              and solar/cloud sky checks.
            </p>

            {/* Animated Gemini CLI / Jules style live terminal block */}
            <div className="pa-terminal-card mt-5 w-full min-w-0 overflow-hidden rounded-xl p-3.5 font-mono text-[11px] leading-relaxed sm:text-xs">
              <div className="mb-2 flex items-center justify-between border-b border-[#232736] pb-2 text-[10px] text-[#7a8499]">
                <div className="flex min-w-0 items-center gap-1.5">
                  <span className="size-2 shrink-0 rounded-full bg-rose-500/70" />
                  <span className="size-2 shrink-0 rounded-full bg-amber-400/70" />
                  <span className="size-2 shrink-0 rounded-full bg-emerald-400/70" />
                  <span className="ml-2 truncate">plane-alerts · deterministic-cpa</span>
                </div>
                <span className="shrink-0 text-[#8b7cff]">LIVE</span>
              </div>
              <div className="space-y-1 overflow-x-auto">
                {CLI_LINES.slice(0, cliStep).map((ln, i) => (
                  <div key={ln.text} className="pa-fade-up flex min-w-0 gap-2">
                    <span className="shrink-0 select-none text-[#7c6cff]">{ln.prompt}</span>
                    <span className={`min-w-0 break-words ${ln.accent || "text-[#e4e7f2]"}`}>
                      {ln.text}
                      {i === cliStep - 1 && cliStep < CLI_LINES.length ? (
                        <span className="pa-cursor" aria-hidden="true" />
                      ) : null}
                    </span>
                  </div>
                ))}
                {cliStep >= CLI_LINES.length ? (
                  <div className="flex gap-2 pt-0.5 text-[#7a8499]">
                    <span className="text-[#7c6cff]">$</span>
                    <span>
                      listening for next overhead pass
                      <span className="pa-cursor" aria-hidden="true" />
                    </span>
                  </div>
                ) : null}
              </div>
            </div>

            <div className="mt-6 flex flex-wrap items-center gap-3">
              <Link to={user ? "/app" : "/auth?mode=register"}>
                <Button size="lg">
                  {user ? "Launch Flight Dashboard" : config?.needs_initial_owner_setup ? "Complete Owner Setup" : "Start Free Setup"}
                  <ArrowRight className="size-4" aria-hidden="true" />
                </Button>
              </Link>
              <a href="#leaderboard">
                <Button variant="secondary" size="lg">
                  <Trophy01 className="size-4 text-[#8b7cff]" aria-hidden="true" />
                  Live Network
                </Button>
              </a>
            </div>

            {/* Live Server + Community Stats Strip */}
            <div className="mt-7 grid max-w-lg grid-cols-3 gap-5 border-t border-[#232736] pt-5">
              <div>
                <div className="font-mono text-2xl font-bold text-[#f4f4f8]">
                  {summary.total_aircraft_tracked.toLocaleString()}
                </div>
                <div className="mt-0.5 text-xs text-[#9aa3b8]">Aircraft Tracked</div>
              </div>
              <div>
                <div className="font-mono text-2xl font-bold text-[#f4f4f8]">
                  {summary.total_passes_detected.toLocaleString()}
                </div>
                <div className="mt-0.5 text-xs text-[#9aa3b8]">Verified Passes</div>
              </div>
              <div>
                <div className="pa-gradient-text font-mono text-2xl font-bold">
                  {summary.total_rare_passes.toLocaleString()}
                </div>
                <div className="mt-0.5 text-xs text-[#9aa3b8]">Rare Catches</div>
              </div>
            </div>
          </div>

          {/* Right Column: Scroll-Synced Obsidian CPA Approach Corridor Scope */}
          <div className="mt-8 min-w-0 lg:col-span-6 lg:mt-0">
            <div
              data-sc-tilt="4"
              data-sc-spotlight
              className="pa-terminal-card relative overflow-hidden rounded-2xl p-4 sm:p-5"
            >
              <div className="pointer-events-none absolute inset-x-0 top-0 h-24 bg-gradient-to-b from-[#7c6cff]/10 to-transparent pa-scan-glow" aria-hidden="true" />

              <div className="flex items-center justify-between gap-3 border-b border-[#232736] pb-3">
                <div className="flex items-center gap-2">
                  <Compass03 className="size-4 text-[#8b7cff]" aria-hidden="true" />
                  <span className="font-mono text-xs font-semibold uppercase tracking-wider text-[#d4d8e6]">
                    CPA Approach Corridor · Scroll-Synced
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => setMotionPaused((v) => !v)}
                  className="rounded-md border border-[#2b3146] bg-[#141722] px-2.5 py-1 font-mono text-[11px] text-[#9aa3b8] hover:border-[#8b7cff]/60 hover:text-[#f4f4f8] cursor-pointer"
                >
                  {motionPaused ? "Resume" : "Pause"}
                </button>
              </div>

              <div className="mt-4 grid gap-4 sm:grid-cols-12 sm:items-center">
                <div className="sm:col-span-7">
                  <svg
                    viewBox="0 0 360 280"
                    className="w-full rounded-xl border border-[#232736] bg-[#07070a]"
                    role="img"
                    aria-label="Live overhead radar approach trajectory diagram"
                  >
                    <circle cx="180" cy="140" r="112" fill="none" stroke="#232736" strokeWidth="1" />
                    <circle cx="180" cy="140" r="74" fill="none" stroke="#31364f" strokeWidth="1" strokeDasharray="4 4" />
                    <circle cx="180" cy="140" r="36" fill="none" stroke="#7c6cff" strokeOpacity="0.55" strokeWidth="1.2" />
                    <line x1="180" y1="18" x2="180" y2="262" stroke="#1e2230" strokeWidth="1" />
                    <line x1="40" y1="140" x2="320" y2="140" stroke="#1e2230" strokeWidth="1" />
                    <g ref={sweepRef} transform={`rotate(${sweepDeg} 180 140)`}>
                      <line x1="180" y1="140" x2="180" y2="28" stroke="#8b7cff" strokeOpacity="0.65" strokeWidth="1.6" />
                    </g>
                    <path
                      d="M 48 236 Q 170 72 312 138"
                      fill="none"
                      stroke="#38bdf8"
                      strokeWidth="2"
                      strokeDasharray="5 4"
                      strokeOpacity="0.8"
                    />
                    <circle cx="180" cy="140" r="4.5" fill="#f4f4f8" />
                    <g ref={planeDotRef} transform={`translate(${planeX} ${planeY})`}>
                      <circle r="11" fill="#8b7cff" fillOpacity="0.22" />
                      <circle r="4.5" fill="#38bdf8" />
                    </g>
                    <text x="14" y="24" fill="#9aa3b8" fontSize="10" fontFamily="JetBrains Mono, monospace">
                      15 KM RADIUS · TERRAIN LOS CLEAR
                    </text>
                    <text ref={progressTextRef} x="14" y="266" fill="#c7bfff" fontSize="10" fontFamily="JetBrains Mono, monospace">
                      {`CORRIDOR PROGRESS ${Math.round(p * 100)}%`}
                    </text>
                  </svg>
                </div>

                <div className="space-y-2.5 sm:col-span-5">
                  <div className="rounded-xl border border-[#272c3d] bg-[#131620] p-3">
                    <div className="flex items-center justify-between">
                      <span className="font-mono text-[10px] text-[#9aa3b8]">SAMPLE CATCH</span>
                      <Badge tone="brand">96 / 100</Badge>
                    </div>
                    <div className="mt-1 font-display text-lg font-bold text-[#f4f4f8]">ADB345F · A124</div>
                    <div className="text-xs text-[#9aa3b8]">Antonov An-124 · Rare Heavy</div>
                  </div>

                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="rounded-xl border border-[#232736] bg-[#0e1017] p-2.5">
                      <div className="font-mono text-[10px] uppercase text-[#9aa3b8]">ETA</div>
                      <div ref={etaTextRef} className="mt-0.5 font-mono text-base font-semibold text-[#f4f4f8]">
                        {Math.floor(etaSeconds / 60)}:{String(etaSeconds % 60).padStart(2, "0")}
                      </div>
                    </div>
                    <div className="rounded-xl border border-[#232736] bg-[#0e1017] p-2.5">
                      <div className="font-mono text-[10px] uppercase text-[#9aa3b8]">CPA</div>
                      <div ref={cpaTextRef} className="mt-0.5 font-mono text-base font-semibold text-[#38bdf8]">
                        {cpaKm} km
                      </div>
                    </div>
                  </div>

                  <div className="rounded-xl border border-[#232736] bg-[#0e1017] p-2.5">
                    <div className="flex items-center justify-between text-xs">
                      <span className="text-[#9aa3b8]">Max Elevation</span>
                      <span ref={elevTextRef} className="font-mono font-semibold text-[#f4f4f8]">{elevDeg}°</span>
                    </div>
                    <div className="mt-1.5 flex items-center justify-between text-xs">
                      <span className="text-[#9aa3b8]">Sky Check</span>
                      <span className="font-mono text-emerald-300">Clear · Daylight</span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* ACT 2 — Silky GPU-Composited Horizontal ScrollCraft Pan Rail */}
      <section
        id="telemetry-rail"
        data-sc-act="pan"
        data-sc-span="2.0"
        data-sc-drift="#0b0c12"
        className="border-b border-[#1d202c]"
      >
        <div
          data-sc-stage
          className="pa-sc-stage flex flex-col justify-center py-14 lg:py-10"
        >
          <div className="mx-auto mb-7 flex w-full max-w-7xl items-end justify-between gap-4 px-5 sm:px-8">
            <div className="max-w-2xl">
              <div className="font-mono text-xs font-semibold uppercase tracking-widest text-[#8b7cff]">
                Built for Real Spotters
              </div>
              <h2 className="mt-2 font-display text-3xl font-bold tracking-tight text-[#f4f4f8] sm:text-4xl">
                Zero Telegram required. Zero router port forwarding.
              </h2>
            </div>

            <div className="flex items-center gap-2 lg:hidden">
              <button
                type="button"
                aria-label="Scroll capabilities left"
                onClick={() => scrollPanViewport(-1)}
                className="flex size-9 items-center justify-center rounded-lg border border-[#272c3d] bg-[#141722] text-[#d4d8e6] hover:border-[#8b7cff] cursor-pointer"
              >
                <ChevronLeft className="size-4" aria-hidden="true" />
              </button>
              <button
                type="button"
                aria-label="Scroll capabilities right"
                onClick={() => scrollPanViewport(1)}
                className="flex size-9 items-center justify-center rounded-lg border border-[#272c3d] bg-[#141722] text-[#d4d8e6] hover:border-[#8b7cff] cursor-pointer"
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
                    className="group w-[300px] shrink-0 rounded-2xl border border-[#232736] bg-[#11131a] p-6 transition-colors duration-200 hover:border-[#7c6cff]/60 sm:w-[360px] [contain:layout_style_paint]"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="flex size-10 items-center justify-center rounded-xl border border-[#7c6cff]/35 bg-[#7c6cff]/12 transition-transform duration-200 group-hover:scale-105">
                        <Icon className="size-5 text-[#c7bfff]" aria-hidden="true" />
                      </span>
                      <Badge tone="neutral">{item.tag}</Badge>
                    </div>
                    <h3 className="mt-5 font-display text-xl font-bold text-[#f4f4f8]">{item.title}</h3>
                    <p className="mt-2 text-sm leading-relaxed text-[#9aa3b8]">{item.body}</p>
                  </article>
                );
              })}
            </div>
          </div>
        </div>
      </section>

      {/* ACT 3 — Live Community Leaderboard & Server Rare Catches */}
      <section
        id="leaderboard"
        data-sc-act="flow"
        data-sc-drift="#09090b"
        className="mx-auto max-w-7xl px-5 py-20 sm:px-8"
      >
        <div className="flex flex-col justify-between gap-6 border-b border-[#232736] pb-8 md:flex-row md:items-end">
          <div>
            <div className="inline-flex items-center gap-2 font-mono text-xs font-semibold uppercase tracking-widest text-[#8b7cff]">
              <Trophy01 className="size-4" aria-hidden="true" />
              Live Community Network
            </div>
            <h2 className="mt-2 font-display text-3xl font-extrabold tracking-tight text-[#f4f4f8] sm:text-4xl">
              Top Local Hosters Leaderboard
            </h2>
            <p className="mt-2 max-w-[60ch] text-sm text-[#9aa3b8]">
              Opt-in rankings of self-hosted Plane Alerts nodes combined with live main-server rare catches. Coordinates and emails are never exposed.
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
                    ? "border-[#8b7cff] bg-[#7c6cff]/18 text-[#f4f4f8]"
                    : "border-[#232736] bg-[#11131a] text-[#9aa3b8] hover:text-[#f4f4f8]"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <div className="mt-6 grid grid-cols-2 gap-3 sm:grid-cols-4">
          {[
            { label: "Active Online Nodes", value: summary.online_nodes.toLocaleString() },
            { label: "Opted-In Hosters", value: summary.total_hosters.toLocaleString() },
            { label: "Aircraft Tracked", value: summary.total_aircraft_tracked.toLocaleString() },
            { label: "Rare Catches (All)", value: summary.total_rare_passes.toLocaleString() },
          ].map((stat) => (
            <div key={stat.label} className="rounded-xl border border-[#232736] bg-[#11131a] px-4 py-3.5">
              <div className="font-mono text-xl font-bold text-[#f4f4f8]">{stat.value}</div>
              <div className="mt-0.5 text-xs text-[#9aa3b8]">{stat.label}</div>
            </div>
          ))}
        </div>

        <div className="mt-6 overflow-hidden rounded-2xl border border-[#232736] bg-[#11131a]">
          {loadingLb ? (
            <div className="p-10 text-center text-sm text-[#9aa3b8]">Loading live hoster rankings...</div>
          ) : leaders.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-6 py-14 text-center">
              <Server01 className="size-10 text-[#8b7cff]" aria-hidden="true" />
              <h3 className="mt-4 font-display text-xl font-bold text-[#f4f4f8]">
                Claim Rank #1 on the Plane Alerts Network
              </h3>
              <p className="mt-2 max-w-md text-sm text-[#9aa3b8]">
                Install Plane Alerts on a Raspberry Pi or home server, pair it with your 6-digit code, and your station appears here automatically in real time.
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
                  <tr className="border-b border-[#232736] bg-[#141722] font-mono text-[11px] uppercase tracking-wider text-[#9aa3b8]">
                    <th className="px-4 py-3">Rank</th>
                    <th className="px-4 py-3">Station</th>
                    <th className="px-4 py-3">Region &amp; Receiver</th>
                    <th className="px-4 py-3 text-right">Rare</th>
                    <th className="px-4 py-3 text-right">Passes</th>
                    <th className="px-4 py-3 text-right">Uptime</th>
                    <th className="px-4 py-3 text-right">Score</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#1e2230]">
                  {leaders.map((row) => (
                    <tr key={row.node_id} className="transition-colors hover:bg-[#171a26]">
                      <td className="px-4 py-3.5 font-mono font-bold text-[#8b7cff]">#{row.rank}</td>
                      <td className="px-4 py-3.5">
                        <div className="flex items-center gap-2">
                          <span className={`size-2 rounded-full ${row.is_online ? "bg-emerald-400" : "bg-zinc-600"}`} />
                          <span className="font-semibold text-[#f4f4f8]">{row.display_handle}</span>
                        </div>
                        <div className="mt-0.5 text-xs text-[#9aa3b8]">{row.station_name}</div>
                      </td>
                      <td className="px-4 py-3.5">
                        <div className="text-xs text-[#d4d8e6]">{row.region_label}</div>
                        <Badge tone="neutral" className="mt-1">{row.receiver_type}</Badge>
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono font-semibold text-amber-300">
                        {row.total_rare_passes.toLocaleString()}
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono text-[#d4d8e6]">
                        {row.total_passes_detected.toLocaleString()}
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono text-[#9aa3b8]">
                        {row.uptime_hours}h · {row.current_streak_days}d
                      </td>
                      <td className="px-4 py-3.5 text-right font-mono text-base font-bold text-[#f4f4f8]">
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

      {/* ACT 4 — Public API v1 & Self-Host Split Close */}
      <section id="self-host" className="border-t border-[#1d202c] bg-[#0b0c12] py-16">
        <div className="mx-auto grid max-w-7xl gap-6 px-5 sm:px-8 md:grid-cols-2">
          <div className="pa-terminal-card min-w-0 overflow-hidden rounded-2xl p-6 sm:p-7">
            <Badge tone="brand" className="font-mono">No Account · 120 req/min · 5,000 req/day</Badge>
            <h3 className="mt-3 font-display text-2xl font-bold text-[#f4f4f8]">
              Open Public Aviation API v1
            </h3>
            <p className="mt-2 text-sm leading-relaxed text-[#9aa3b8]">
              Query live overhead aircraft, Next 60 forecasts, NOAA solar/cloud visibility, airframe metadata, and community stats with generous per-IP rate limits — zero signup required.
            </p>
            <div className="mt-4 flex min-w-0 items-center justify-between gap-2 overflow-hidden rounded-lg border border-[#272c3d] bg-[#09090b] px-3 py-2 font-mono text-xs text-[#c7bfff]">
              <span className="min-w-0 flex-1 truncate">{API_CURL_EXAMPLE}</span>
              <button
                type="button"
                onClick={handleCopyCurl}
                aria-label="Copy curl command"
                className="shrink-0 rounded-md p-1 text-[#9aa3b8] hover:bg-[#171a24] hover:text-[#f4f4f8] cursor-pointer"
              >
                {copiedCurl ? <Check className="size-4 text-emerald-400" aria-hidden="true" /> : <Copy01 className="size-4" aria-hidden="true" />}
              </button>
            </div>
            <div className="mt-5 flex flex-wrap gap-3">
              <a href="/api/v1/docs">
                <Button>
                  Explore API Docs
                  <ArrowRight className="size-4" aria-hidden="true" />
                </Button>
              </a>
            </div>
          </div>

          <div className="rounded-2xl border border-[#232736] bg-[#11131a] p-7">
            <Badge tone="neutral">Community Self-Hoster · 0.0.0.0</Badge>
            <h3 className="mt-3 font-display text-2xl font-bold text-[#f4f4f8]">
              Host on Raspberry Pi or Linux
            </h3>
            <p className="mt-2 text-sm leading-relaxed text-[#9aa3b8]">
              Use either the Web App or Telegram (<span className="text-[#f4f4f8]">@PlaneSpotterXYZBot</span>). Self-hosted nodes bind to{" "}
              <code className="font-mono text-[#38bdf8]">0.0.0.0:8000</code> and pair over an outbound relay with zero port forwarding.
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

        <footer className="mx-auto mt-12 flex max-w-7xl flex-wrap items-center justify-between gap-4 border-t border-[#1d202c] px-5 pt-6 text-xs text-[#7a8499] sm:px-8">
          <div>Plane Alerts v{config?.version || "8.2"} · Deterministic ADS-B Spotting Intelligence</div>
          <div>Web App &amp; Telegram Bot: @PlaneSpotterXYZBot</div>
        </footer>
      </section>
    </div>
  );
}
