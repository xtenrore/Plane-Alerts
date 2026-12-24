import { clamp, mix, smooth } from "@/lib/scrub";
import { outline, shapeFor } from "@/lib/silhouette";

/** Air streaming around an ellipse (the headline), computed with a Joukowski map. Traffic rides the streamlines from right to left. */
export interface Arc { cx: number; top: number; X: number; Y: number }
interface Line { side: 1 | -1; psi: number; ys: Float32Array }
interface Plane { line: number; x: number; v: number; path: Path2D; box: number; hero: boolean; name: string }

const INK = "11,13,16", BLUE = "20,62,232";
const TYPES = ["B77W", "A388", "C17", "A20N", "GLF6", "B744", "A359", "C130", "B38M", "A124", "B789", "E35L"];

export class Flow {
  private g: CanvasRenderingContext2D; private w = 0; private h = 0; private lines: Line[] = []; private planes: Plane[] = [];
  private step = 12; private box = { cx: 0, cy: 0, A: 1, B: 1 }; private t0 = 0; private last = 0; private heroLine = 0; private px = 0.8;
  constructor(private cv: HTMLCanvasElement, private still: boolean) { this.g = cv.getContext("2d")!; }

  layout(w: number, h: number, box: { cx: number; cy: number; A: number; B: number }) {
    const dpr = Math.min(devicePixelRatio || 1, 2), small = w < 760;
    this.cv.width = Math.round(w * dpr); this.cv.height = Math.round(h * dpr); this.g.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.w = w; this.h = h; this.box = box; this.px = small ? 0.62 : 0.94;
    const gap = small ? 12 : 15, n = Math.ceil(h / gap) + 6, a = (box.A + box.B) / 2, c2 = a * (box.A - a), cols = Math.ceil(w / this.step) + 2;
    /** Stream function at a point above the axis. */
    const psi = (x: number, y: number) => {
      const re = x * x - y * y - 4 * c2, im = 2 * x * y, m = Math.sqrt(Math.hypot(re, im)), th = Math.atan2(im, re) / 2;
      let zr = (x + m * Math.cos(th)) / 2, zi = (y + m * Math.sin(th)) / 2;
      const zr2 = (x - m * Math.cos(th)) / 2, zi2 = (y - m * Math.sin(th)) / 2;
      if (zr2 * zr2 + zi2 * zi2 > zr * zr + zi * zi) { zr = zr2; zi = zi2; }
      const r2 = zr * zr + zi * zi;
      return zi * (1 - (a * a) / r2);
    };
    this.lines = [];
    for (const side of [-1, 1] as const) for (let j = 0; j < n; j++) {
      const p = (j + 0.5) * gap, ys = new Float32Array(cols);
      for (let i = 0; i < cols; i++) {
        const x = i * this.step - box.cx, in_ = Math.abs(x) < box.A ? box.B * Math.sqrt(1 - (x / box.A) ** 2) : 0;
        let lo = in_, hi = p + box.B + 40;
        for (let k = 0; k < 20; k++) { const m = (lo + hi) / 2; if (psi(x, m) < p) lo = m; else hi = m; }
        ys[i] = box.cy + side * (lo + hi) / 2;
      }
      if (side < 0 ? Math.max(...ys) > -20 : Math.min(...ys) < h + 20) this.lines.push({ side, psi: p, ys });
    }
    const up = this.lines.map((l, i) => ({ l, i })).filter((o) => o.l.side < 0), dn = this.lines.map((l, i) => ({ l, i })).filter((o) => o.l.side > 0);
    this.heroLine = up[Math.min(2, up.length - 1)]?.i ?? 0;
    const count = small ? 7 : 12;
    if (this.planes.length !== count) this.planes = Array.from({ length: count }, (_, i) => {
      const hero = i === 0, s = shapeFor(hero ? "A388" : TYPES[(i * 5 + 1) % TYPES.length]);
      return { line: 0, x: 0, v: 0, path: new Path2D(outline(s)), box: Math.max(s.span, s.len), hero, name: s.name };
    });
    this.planes.forEach((p, i) => {
      if (p.hero) { p.line = this.heroLine; p.x = w * 0.8; p.v = small ? 17 : 30; return; }
      const pool = i % 2 ? dn : up, k = Math.floor(((i * 0.618) % 1) * 0.86 * pool.length + 0.12 * pool.length) + (i % 2 ? 0 : 2);
      p.line = pool[Math.min(k, pool.length - 1)]?.i ?? 0; p.x = w * ((i * 0.377 + 0.11) % 1.05); p.v = 15 + ((i * 7) % 5) * 5;
    });
  }
  private y(l: Line, x: number) { const f = clamp(x / this.step, 0, l.ys.length - 1.001), i = f | 0; return mix(l.ys[i], l.ys[i + 1], f - i); }

  /** `k` is how far the scroll has taken the picture apart: 0 is the opening, 1 leaves only the blue path as an arc. */
  draw(ms: number, k: number, arc: Arc) {
    const { g, w, h } = this; if (!w) return;
    if (!this.t0) this.t0 = ms;
    const t = this.still ? 9 : (ms - this.t0) / 1000, dt = this.last ? Math.min(0.05, (ms - this.last) / 1000) : 0; this.last = ms;
    g.clearRect(0, 0, w, h); g.lineCap = "round"; g.lineJoin = "round";
    const gone = clamp(1 - k * 1.7), push = k * k * h * 0.75;
    if (gone > 0) for (let i = 0; i < this.lines.length; i++) {
      const l = this.lines[i]; if (i === this.heroLine) continue;
      const f = 1 - Math.pow(1 - clamp((t - l.psi / 900) / 1.9), 4); if (f <= 0) continue;
      const from = w * (1 - f) - 14, off = l.side * push * (0.4 + l.psi / h);
      g.strokeStyle = `rgba(${INK},${(0.1 + 0.34 * Math.exp(-l.psi / 120)) * gone})`; g.lineWidth = 1;
      g.beginPath(); let on = false;
      for (let c = l.ys.length - 1; c >= 0; c--) { const x = c * this.step; if (x < from) break; on ? g.lineTo(x, l.ys[c] + off) : g.moveTo(x, l.ys[c] + off); on = true; }
      g.stroke();
    }
    // The blue one is the flight worth going outside for. Its streamline becomes the arc everything else travels on.
    const hl = this.lines[this.heroLine], e = smooth((k - 0.12) / 0.8), f = 1 - Math.pow(1 - clamp((t - 0.25) / 1.7), 4);
    if (hl && f > 0) {
      g.strokeStyle = `rgba(${BLUE},1)`; g.lineWidth = 2; g.beginPath(); let on = false;
      for (let c = hl.ys.length - 1; c >= 0; c--) {
        const x = c * this.step; if (x < w * (1 - f) - 14) break;
        const dx = x - arc.cx, q = Math.min(0.999, Math.abs(dx) / arc.X), ay = arc.top + arc.Y * (1 - Math.sqrt(1 - q * q)), y = mix(hl.ys[c], ay, e);
        on ? g.lineTo(x, y) : g.moveTo(x, y); on = true;
      }
      g.stroke();
    }
    const show = clamp((t - 1.1) / 0.8) * clamp(1 - k * 2.4);
    if (show > 0) for (const p of this.planes) {
      p.x -= p.v * dt; const m = p.box * this.px; if (p.x < -m * 2) p.x = w + m * 1.5;
      const l = this.lines[p.line]; if (!l) continue;
      const off = p.hero ? 0 : l.side * push * (0.4 + l.psi / h), y = this.y(l, p.x) + off, slope = Math.atan2(this.y(l, p.x - 14) - this.y(l, p.x + 14), -28);
      g.save(); g.globalAlpha = show; g.translate(p.x, y); g.rotate(slope + Math.PI / 2); g.scale(this.px, this.px);
      g.strokeStyle = "#fff"; g.lineWidth = 9; g.stroke(p.path); g.fillStyle = p.hero ? `rgb(${BLUE})` : `rgb(${INK})`; g.fill(p.path); g.restore();
      if (p.hero && y - m * 0.62 > 26) {
        const s = (p.x - this.box.cx) / p.v * 4, txt = s > 0 ? `${p.name}, closest in ${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}` : `${p.name}, on its way out`;
        g.globalAlpha = show; g.font = `600 ${this.w < 760 ? 13 : 15}px "Mona Sans Variable", Helvetica, sans-serif`; const tw = g.measureText(txt).width, tx = clamp(p.x - tw / 2, 14, w - tw - 14), ty = y - m * 0.62 - 8;
        g.lineWidth = 7; g.strokeStyle = "#fff"; g.strokeText(txt, tx, ty); g.fillStyle = `rgb(${BLUE})`; g.fillText(txt, tx, ty); g.globalAlpha = 1;
      }
    }
  }
}
