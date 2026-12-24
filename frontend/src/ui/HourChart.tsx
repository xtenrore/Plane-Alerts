import { useEffect, useRef, useState } from "react";
import { eta, km } from "@/lib/format";
import { PlaneGlyph } from "./kit";

export interface HourItem { key: string; callsign: string; type?: string; category?: string; at: number; closest: number | null; confidence?: string }

/** The next hour. Left edge is now; the lower an aircraft sits, the closer it will pass. */
export function HourChart({ items, radius, onPick, height = 320 }: { items: HourItem[]; radius: number; onPick?: (key: string) => void; height?: number }) {
  const ref = useRef<HTMLDivElement>(null), [w, setW] = useState(900), [now, setNow] = useState(Date.now());
  useEffect(() => { const ro = new ResizeObserver(([e]) => setW(e.contentRect.width)); ro.observe(ref.current!); return () => ro.disconnect(); }, []);
  useEffect(() => { const t = window.setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, []);
  const top = 30, ground = height - 44, max = Math.max(radius, ...items.map((i) => i.closest ?? 0), 5), left = 14, right = w - 40;
  const placed: { x: number; y: number; w: number }[] = [];
  const live = items.map((i) => ({ ...i, left: (i.at - now) / 1000 })).filter((i) => i.left > 0 && i.left <= 3660).sort((a, b) => a.left - b.left);
  const steps = max > 60 ? 40 : max > 30 ? 20 : max > 12 ? 10 : 5;
  const yOf = (d: number) => ground - 16 - (Math.min(d, max) / max) * (ground - top - 20);
  return (
    <div ref={ref} className="hour" style={{ height }} role="group" aria-label={`${live.length} aircraft expected in the next hour`}>
      {Array.from({ length: Math.floor(max / steps) }, (_, i) => (i + 1) * steps).map((d) => <div key={d} className="hour-line" style={{ top: yOf(d) }}><span>{d} km</span></div>)}
      <div className="hour-ground" style={{ top: ground }} />
      {[0, 15, 30, 45, 60].map((m) => <span key={m} className="hour-tick" style={{ left: left + (m / 60) * (right - left), top: ground + 11 }}>{m ? (w < 520 ? m : `${m} min`) : "Now"}</span>)}
      {live.map((i) => {
        const x = left + (i.left / 3600) * (right - left), y = yOf(i.closest ?? max), lw = i.callsign.length * 8.4 + 8;
        const free = !placed.some((p) => Math.abs(p.y - y) < 19 && x + 18 < p.x + p.w && x + lw + 18 > p.x) && !live.some((o) => { if (o === i) return false; const ox = left + (o.left / 3600) * (right - left), oy = yOf(o.closest ?? max); return Math.abs(oy - y) < 15 && ox > x + 6 && ox < x + lw + 24; });
        if (free) placed.push({ x: x + 14, y, w: lw + 6 });
        return (
          <button key={i.key} type="button" className={`hour-p ${free ? "named" : ""} ${(i.confidence || "").toLowerCase()}`} style={{ transform: `translate(${x}px, ${y}px)` }} onClick={() => onPick?.(i.key)} disabled={!onPick} aria-label={`${i.callsign}, in ${eta(i.left)}, closest ${km(i.closest)}`}>
            <PlaneGlyph type={i.type} category={i.category} size={22} heading={270} /><span>{i.callsign}</span>
          </button>
        );
      })}
      {!live.length ? <p className="hour-none">Nothing expected right now.</p> : null}
    </div>
  );
}
