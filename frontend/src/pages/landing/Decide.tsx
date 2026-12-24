import { useMemo, useRef } from "react";
import { outline, shapeFor } from "@/lib/silhouette";
import { clamp, useScrub, useStill } from "@/lib/scrub";

const ME = { x: 500, y: 520 }, KM = 23, RING = 10;
const SCENES = [
  { type: "A388", d: "M1120 120 L-140 836", h: "This one is yours.", p: "It holds its course and will pass inside your circle. You get an alert with minutes to spare.", tag: "Alert sent", tone: "go", from: 0.1 },
  { type: "A20N", d: "M1120 250 L812 385 C690 440 660 520 676 640 L712 905", h: "This one is landing.", p: "For a while it points straight at you. Then it turns for the runway, and your phone stays in your pocket.", tag: "Nothing sent", tone: "off", from: 2 },
  { type: "B77W", d: "M1120 700 L850 640 C700 600 640 480 700 330 C740 230 800 120 860 -80", h: "This one changes its mind.", p: "The alert had gone out when it turned. A second message tells you it is off, so you can stay on the sofa.", tag: "Turned away", tone: "bad", from: 0.12 },
];
type Els = { path: SVGPathElement; done: SVGPathElement; plane: SVGGElement; ray: SVGLineElement; miss: SVGLineElement; cp: SVGCircleElement; num: HTMLElement; tag: HTMLElement; ring: SVGCircleElement };

function pose(path: SVGPathElement, len: number, f: number) {
  const s = len * f, a = path.getPointAtLength(Math.max(0, s - 4)), b = path.getPointAtLength(Math.min(len, s + 4)), p = path.getPointAtLength(s), L = Math.hypot(b.x - a.x, b.y - a.y) || 1;
  return { x: p.x, y: p.y, dx: (b.x - a.x) / L, dy: (b.y - a.y) / L };
}
function paint(e: Els, i: number, f: number, len: number) {
  const q = pose(e.path, len, f), along = (ME.x - q.x) * q.dx + (ME.y - q.y) * q.dy, a = Math.max(0, along), cx = q.x + q.dx * a, cy = q.y + q.dy * a, km = Math.hypot(cx - ME.x, cy - ME.y) / KM;
  const onFinal = i === 1 && f > 0.5, alive = along > 0 && !onFinal, hit = alive && km < RING;
  e.plane.setAttribute("transform", `translate(${q.x} ${q.y}) rotate(${(Math.atan2(q.dy, q.dx) * 180) / Math.PI + 90}) scale(1.35)`);
  e.done.style.strokeDasharray = `${len * f} ${len}`;
  const show = alive ? "1" : "0"; e.ray.style.opacity = e.miss.style.opacity = e.cp.style.opacity = show;
  e.ray.setAttribute("x1", String(q.x)); e.ray.setAttribute("y1", String(q.y)); e.ray.setAttribute("x2", String(q.x + q.dx * 1700)); e.ray.setAttribute("y2", String(q.y + q.dy * 1700));
  e.miss.setAttribute("x2", String(cx)); e.miss.setAttribute("y2", String(cy)); e.cp.setAttribute("cx", String(cx)); e.cp.setAttribute("cy", String(cy));
  e.ring.classList.toggle("hit", hit);
  const S = SCENES[i], state = i === 0 ? (f > S.from ? "go" : "wait") : i === 1 ? (onFinal ? "off" : "wait") : f > 0.42 ? "bad" : f > S.from ? "go" : "wait";
  e.tag.className = `verdict-tag ${state}`; e.tag.textContent = state === "wait" ? "Watching" : state === "go" ? "Alert sent" : S.tag;
  e.num.textContent = onFinal ? "On final approach" : along <= 0 ? (i === 0 ? "Passed you" : "Flying away") : `On this course: ${km.toFixed(1)} km from you`;
}

/** Three aircraft, three decisions. The dashed line is the real closest-approach sum, redone at every scroll position. */
export function Decide() {
  const box = useRef<HTMLElement>(null), still = useStill(), scenes = useRef<(HTMLDivElement | null)[]>([]), texts = useRef<(HTMLDivElement | null)[]>([]), lens = useRef<number[]>([]);
  const els = (i: number): Els | null => { const g = scenes.current[i], t = texts.current[i]; if (!g || !t) return null; const s = <T extends Element>(q: string, r: Element = g) => r.querySelector(q) as unknown as T; return { path: s(".d-path"), done: s(".d-done"), plane: s(".d-plane"), ray: s(".d-ray"), miss: s(".d-miss"), cp: s(".d-cp"), ring: s(".d-ring"), num: s(".d-num", t), tag: s(".verdict-tag", t) }; };
  const cache = useRef<(Els | null)[]>([]);
  useScrub(box, (y, vh) => {
    const step = vh * 1.15, s = clamp(y / step, -0.4, SCENES.length + 0.3);
    SCENES.forEach((_, i) => {
      const e = (cache.current[i] ??= els(i)); if (!e) return;
      const l = (lens.current[i] ??= e.path.getTotalLength()), f = s - i, vis = i === 0 && f < 0.5 ? 1 : clamp((f + 0.02) / 0.1), out = i === SCENES.length - 1 ? 1 : clamp((1 - f) / 0.1), o = Math.min(vis, out);
      scenes.current[i]!.style.opacity = texts.current[i]!.style.opacity = String(o); texts.current[i]!.style.transform = `translate3d(0,${(1 - vis) * 36 - (1 - out) * 36}px,0)`;
      if (o > 0) paint(e, i, clamp(0.04 + f * 0.92, 0.02, 0.985), l);
    });
  }, !still);
  const glyphs = useMemo(() => SCENES.map((s) => outline(shapeFor(s.type))), []);
  const mount = (i: number) => (n: HTMLDivElement | null) => { scenes.current[i] = n; if (n && still) requestAnimationFrame(() => { const e = els(i); if (e) paint(e, i, [0.3, 0.62, 0.55][i], e.path.getTotalLength()); }); };
  return (
    <section ref={box} className="decide" id="how" aria-label="How an alert is decided">
      <div className="decide-pin">
        <div className="decide-maps">{SCENES.map((s, i) => (
          <div key={s.h} className="d-scene" ref={mount(i)} style={still ? undefined : { opacity: i ? 0 : 1 }}>
            <svg viewBox="0 0 1000 1000" aria-hidden>
              {[5, 15, 20].map((r) => <circle key={r} cx={ME.x} cy={ME.y} r={r * KM} className="d-grid" />)}
              <circle cx={ME.x} cy={ME.y} r={RING * KM} className="d-ring" /><text x={ME.x} y={ME.y - RING * KM - 14} className="d-lab" textAnchor="middle">your circle, 10 km</text>
              {i === 1 ? <g transform="translate(722 905) rotate(172)" className="d-rwy"><rect x="-17" y="-80" width="34" height="160" /><path d="M0 -66V66" /></g> : null}
              <path d={s.d} className="d-path" /><path d={s.d} className="d-done" style={{ strokeDasharray: "0 9999" }} />
              <line className="d-ray" /><line className="d-miss" x1={ME.x} y1={ME.y} /><circle className="d-cp" r="8" />
              <circle cx={ME.x} cy={ME.y} r="11" className="d-me" /><text x={ME.x + 17} y={ME.y + 27} className="d-lab you">You</text>
              <g className="d-plane"><path d={glyphs[i]} /></g>
            </svg>
          </div>))}</div>
        <div className="decide-texts">{SCENES.map((s, i) => <div key={s.h} ref={(n) => { texts.current[i] = n; }} style={still ? undefined : { opacity: i ? 0 : 1 }}><h2>{s.h}</h2><p>{s.p}</p><div className="d-read"><span className="verdict-tag wait">Watching</span><span className="d-num" /></div></div>)}</div>
      </div>
    </section>
  );
}
