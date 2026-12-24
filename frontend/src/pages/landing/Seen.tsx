import { useMemo, useRef } from "react";
import { Link } from "react-router-dom";
import { int } from "@/lib/format";
import { shapeFor, typeName } from "@/lib/silhouette";
import { clamp, useScrub, useStill } from "@/lib/scrub";
import { Button, Empty, PlaneGlyph } from "@/ui/kit";
import { type Board, distinct } from "./data";

/** Coarse on purpose. An exact time and distance next to a callsign would let anyone work out where a user lives. */
function ago(iso: string) { const h = Math.floor((Date.now() - Date.parse(iso)) / 3_600_000); return h < 1 ? "this hour" : h < 24 ? `${h} h ago` : h < 48 ? "yesterday" : `${Math.floor(h / 24)} days ago`; }

/** What this server really logged last, one of each type, drawn from true dimensions on one scale. */
export function Seen({ board, err, retry, signedIn }: { board: Board | null; err: boolean; retry: () => void; signedIn: boolean }) {
  const box = useRef<HTMLElement>(null), row = useRef<HTMLUListElement>(null), still = useStill();
  const list = useMemo(() => { const seen = new Set<string>(); return distinct(board?.recent_flights ?? []).filter((f) => typeName(f.aircraft_type) && !seen.has(f.aircraft_type) && seen.add(f.aircraft_type)).slice(0, 12); }, [board]);
  useScrub(box, (y, vh) => {
    const r = row.current, b = box.current; if (!r || !b) return;
    const p = clamp(y / Math.max(1, b.offsetHeight - vh)); r.style.transform = `translate3d(${-p * Math.max(0, r.scrollWidth - innerWidth)}px,0,0)`;
  }, !still && list.length > 0);
  const s = board?.summary;
  return (
    <section ref={box} className={`seen ${list.length > 3 && !still ? "run" : ""}`} id="log" aria-label="Recently seen">
      <div className="seen-pin">
        <div className="seen-head"><h2>What just went over.</h2>
          <div>{s ? <p><b>{int(s.total_passes_detected)}</b> passes logged by this server, <b>{int(s.total_aircraft_tracked)}</b> different aircraft, <b>{int(s.total_rare_passes)}</b> of them worth running outside for.</p> : <p>The latest types this server has logged.</p>}<Link className="more" to={signedIn ? "/app?tab=profiles" : "/auth?mode=register"}>{signedIn ? "Choose which ones reach you" : "Choose which ones you hear about"}</Link></div></div>
        {err && !board ? <Empty title="The log is not reachable" action={<Button onClick={retry}>Try again</Button>}>The server did not answer. It may be restarting.</Empty> : board && !board.recent_flights ? null : board && !list.length ? <Empty title="Nothing logged yet">The first aircraft to pass will show up here.</Empty> :
          <ul className="fly-row" ref={row} tabIndex={still ? 0 : undefined}>{list.map((f) => { const t = shapeFor(f.aircraft_type); return (
            <li key={f.icao_hex + f.callsign} className={f.rarity_score >= 60 ? "rare" : ""} style={{ "--span": t.span, "--len": Math.max(t.span, t.len) } as React.CSSProperties}>
              <div className="fly-shape"><PlaneGlyph type={f.aircraft_type} size={100} heading={-90} /></div>
              <b>{t.name}</b><span>{f.callsign}, {ago(f.spotted_at_utc)}</span><span>{f.rarity_score >= 60 ? `Rare, ${f.rarity_score} of 100` : `${f.rarity_score} of 100 for rarity`}</span>
            </li>); })}</ul>}
        {/* A server that does not publish single passes sends no list at all. */}
        {board && !board.recent_flights ? null : <p className="seen-foot">All drawn to one scale. Times are rounded and distances left out, so nobody can work out where a pass was seen from.</p>}
      </div>
    </section>
  );
}
