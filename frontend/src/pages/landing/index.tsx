import { useCallback, useEffect, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { ArrowUpRight } from "lucide-react";
import { apiGet } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { openDoors } from "@/lib/doors";
import { int } from "@/lib/format";
import { Brand, Button, Empty, Segmented, Skeleton } from "@/ui/kit";
import { Api } from "./Api";
import { Decide } from "./Decide";
import { Pass } from "./Pass";
import { Seen } from "./Seen";
import type { Board } from "./data";
import "./landing.css";

type Sort = "score" | "rare_passes" | "passes" | "uptime";
const RELEASES = "https://github.com/xtenrore/plane-alerts/releases/latest";

function Header() {
  const { user, config } = useAuth(), nav = useNavigate(), [down, setDown] = useState(false);
  useEffect(() => { const f = () => setDown(scrollY > 40); f(); addEventListener("scroll", f, { passive: true }); return () => removeEventListener("scroll", f); }, []);
  return (
    <header className={`ld-head ${down ? "down" : ""}`}>
      <Link to="/" className="brand" onClick={() => scrollTo({ top: 0, behavior: "smooth" })}><Brand /></Link>
      <nav aria-label="Site"><a href="#pass">What you get</a><a href="#how">How it decides</a><a href="#log">Seen lately</a><a href="#leaderboard">Stations</a><button type="button" onClick={(e) => void openDoors(e.currentTarget, () => nav("/developers"))}>API</button></nav>
      <div className="ld-act">
        {config?.needs_initial_owner_setup ? <Link className="btn ink sm" to="/setup">Set up owner</Link>
          : user ? <>{user.role !== "user" ? <Link className="btn bare sm" to="/admin-v7">Admin</Link> : null}<Link className="btn ink sm" to="/app">Open app</Link></>
          : <><Link className="btn bare sm" to="/auth">Sign in</Link><Link className="btn ink sm" to="/auth?mode=register">Get alerts</Link></>}
      </div>
    </header>
  );
}

export function LandingPage() {
  const { user, config } = useAuth(), { hash } = useLocation(), nav = useNavigate(), inn = Boolean(user);
  const [board, setBoard] = useState<Board | null>(null), [err, setErr] = useState(false), [sort, setSort] = useState<Sort>("score");
  const load = useCallback(async (s: Sort) => { try { setBoard(await apiGet<Board>(`/api/v7/leaderboard?sort=${s}&limit=60`)); setErr(false); } catch { setErr(true); } }, []);
  useEffect(() => { void load(sort); const t = window.setInterval(() => { if (!document.hidden) void load(sort); }, 60_000); return () => clearInterval(t); }, [sort, load]);
  useEffect(() => { if (hash) document.getElementById(hash.slice(1))?.scrollIntoView(); }, [hash]);
  useEffect(() => { document.title = "Plane Alerts: know what is about to fly over you"; }, []);
  return (
    <div className="ld">
      <a className="skip" href="#how">Skip to content</a>
      <Header />
      <main>
        <Pass signedIn={inn} />
        <Decide />
        <Seen board={board} err={err} retry={() => void load(sort)} signedIn={inn} />
        <Api />
        <section className="homes" id="leaderboard">
          <div className="homes-head"><h2>Stations on the air.</h2><div><p>Run your own copy on a spare PC or a small board, pair it with a six-digit code, and list it here if you like company.</p>
            <div className="acts"><a className="btn ink" href={RELEASES} target="_blank" rel="noreferrer">Download the latest release<ArrowUpRight aria-hidden /></a><Link className="btn line" to={user ? "/app?tab=nodes" : "/auth?next=%2Fapp%3Ftab%3Dnodes"}>Pair a station</Link></div></div></div>
          <Segmented label="Sort stations by" value={sort} onChange={setSort} options={[{ id: "score", label: "Score" }, { id: "rare_passes", label: "Rare passes" }, { id: "passes", label: "All passes" }, { id: "uptime", label: "Uptime" }]} />
          {err && !board ? <Empty title="The list is not reachable" action={<Button onClick={() => void load(sort)}>Try again</Button>}>The server did not answer. It may be restarting.</Empty> : !board ? <Skeleton rows={2} /> : <div className="tbl-wrap"><table className="tbl"><thead><tr><th>Station</th><th>Region</th><th className="r">Aircraft</th><th className="r">Passes</th><th className="r">Rare</th><th className="r">Uptime</th><th className="r">Score</th></tr></thead>
            <tbody>{board.leaders.map((l) => <tr key={l.node_id}><td><span className="st-name"><i className={`lamp ${l.is_online ? "on" : "off"}`} /><b>{l.station_name || l.display_handle}</b><span className="st-sub">{l.display_handle}{l.is_online ? "" : ", offline"}</span></span></td><td>{l.region_label}</td><td className="r num">{int(l.total_aircraft_tracked)}</td><td className="r num">{int(l.total_passes_detected)}</td><td className="r num">{int(l.total_rare_passes)}</td><td className="r num">{int(l.uptime_hours)} h</td><td className="r num"><b>{int(l.score)}</b></td></tr>)}</tbody></table></div>}
          {board && board.leaders.length < 2 ? <p className="homes-hint">One station so far. There is room for yours.</p> : null}
        </section>
      </main>
      <footer className="ld-foot">
        <h2>Be outside in time.</h2>
        <div className="acts"><Link className="btn ink lg" to={user ? "/app" : "/auth?mode=register"}>{user ? "Open the app" : "Get alerts"}</Link><button type="button" className="btn line lg" onClick={(e) => void openDoors(e.currentTarget, () => nav("/developers"))}>Use the API</button></div>
        <div className="foot-row"><span className="brand"><Brand /></span><nav aria-label="Footer"><Link to="/developers">API</Link><a href="https://t.me/PlaneSpotterXYZBot" target="_blank" rel="noreferrer">Telegram bot</a><a href="https://github.com/xtenrore/plane-alerts" target="_blank" rel="noreferrer">GitHub</a><Link to="/auth">Sign in</Link></nav><span>{config ? `Version ${config.version}` : ""}</span></div>
      </footer>
    </div>
  );
}
