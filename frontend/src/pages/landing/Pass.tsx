import { useEffect, useMemo, useRef } from "react";
import { Link, useNavigate } from "react-router-dom";
import { openDoors } from "@/lib/doors";
import { clamp, smooth, useScrub, useStill } from "@/lib/scrub";
import { type Arc, Flow } from "./flow";
import { CameraBack, ChatWindow, Phone, PiAndTerminal, Printout, StripBay } from "./objects";

const ITEMS = [
  { id: "push", tab: "Push", el: <Phone />, h: "Your phone knows first.", p: "The alert lands while the aircraft is still minutes out. It says what is coming, how close it will pass and how high it is." },
  { id: "hour", tab: "Next hour", el: <StripBay />, h: "The next hour, in order.", p: "Every aircraft likely to cross your circle gets a strip with a time and a distance. The far ones start as a maybe and firm up as they close in." },
  { id: "photo", tab: "Camera", el: <CameraBack />, h: "Settings before the shot.", p: "Tell the bot which body and lens you carry. For each pass it works out shutter, aperture and focal length, and where the sun will be." },
  { id: "json", tab: "API", el: <Printout />, h: "Ask it yourself.", p: "This page asked the server a question when you opened it, and that is the answer. You can ask the same way, without signing up." },
  { id: "chat", tab: "Telegram", el: <ChatWindow />, h: "Or keep it in a chat.", p: "Prefer Telegram? The bot sends the same alerts, and answers when you want to know what is on its way." },
  { id: "home", tab: "Self-host", el: <PiAndTerminal />, h: "Or run all of it at home.", p: "A Raspberry Pi is enough. One script installs it, asks you a few questions and keeps itself up to date." },
];
const N = ITEMS.length, HERO = 1.3;
const stepOf = (vh: number) => vh * (innerWidth < 760 ? 0.86 : 1.02);

/** The opening picture, then six things you get, carried right to left over one arc. The scroll position is the clock. */
export function Pass({ signedIn }: { signedIn: boolean }) {
  const box = useRef<HTMLElement>(null), cv = useRef<HTMLCanvasElement>(null), hero = useRef<HTMLDivElement>(null), copy = useRef<HTMLDivElement>(null), rail = useRef<HTMLElement>(null);
  const objs = useRef<(HTMLLIElement | null)[]>([]), caps = useRef<(HTMLDivElement | null)[]>([]);
  const still = useStill(), nav = useNavigate(), geo = useRef<{ k: number; arc: Arc; fit: number[]; edge: number[] }>({ k: 0, arc: { cx: 0, top: 0, X: 1, Y: 1 }, fit: [], edge: [] });
  const flow = useRef<Flow | null>(null), kick = useRef<() => void>(() => {}), now = useRef(-1);

  useEffect(() => {
    const c = cv.current!, f = new Flow(c, still); flow.current = f;
    let raf = 0, seen = true, gone = false;
    const size = () => {
      if (gone || !copy.current || !hero.current) return;
      const w = c.clientWidth, h = c.clientHeight, b = copy.current!.getBoundingClientRect(), o = c.getBoundingClientRect(), m = w < 760, g = geo.current;
      // The clearing around the words: an ellipse that contains the text block's corners at the top and bottom lines.
      const y0 = b.top - o.top - Number(hero.current!.dataset.shift || 0);
      f.layout(w, h, { cx: w / 2, cy: y0 + b.height / 2, A: m ? w * 0.95 : Math.min(w * 0.49, b.width * 0.66 + 40), B: b.height / 2 + (m ? 26 : 34) });
      const peak = h * (m ? 0.385 : 0.375), low = h * 0.94, x = w / 2 + (m ? 130 : 60);
      g.arc = { cx: w / 2, top: peak, X: x / Math.sin(1.08), Y: (low - peak) / (1 - Math.cos(1.08)) };
      objs.current.forEach((el, i) => { if (!el) return; const e = el.firstElementChild as HTMLElement; g.fit[i] = Math.min(1, (h * (m ? 0.46 : 0.53)) / e.offsetHeight, (w * 0.92) / e.offsetWidth); g.edge[i] = w / 2 + (m ? Math.hypot(e.offsetWidth, e.offsetHeight) * g.fit[i] * 0.31 : e.offsetWidth * g.fit[i] * 0.17); });
    };
    const loop = (ms: number) => { raf = 0; f.draw(ms, geo.current.k, geo.current.arc); if (!still && seen && geo.current.k < 0.99) raf = requestAnimationFrame(loop); };
    kick.current = () => { if (!raf && seen && !gone) raf = requestAnimationFrame(loop); };
    const ro = new ResizeObserver(() => { size(); kick.current(); dispatchEvent(new Event("scroll")); }); ro.observe(c); ro.observe(copy.current!);
    const io = new IntersectionObserver(([e]) => { seen = e.isIntersecting; kick.current(); }); io.observe(c);
    void document.fonts?.ready.then(() => { size(); kick.current(); });
    size(); kick.current();
    return () => { gone = true; cancelAnimationFrame(raf); ro.disconnect(); io.disconnect(); };
  }, [still]);

  useScrub(box, (y, vh) => {
    if (!hero.current || !rail.current) return;
    const g = geo.current, step = stepOf(vh), s = (y - HERO * vh) / step, w = innerWidth;
    g.k = clamp(y / (vh * 0.85)); kick.current();
    const hk = clamp(y / (vh * 0.5)), H = hero.current!; H.dataset.shift = String(-hk * 60);
    H.style.transform = `translate3d(0,${-hk * 60}px,0)`; H.style.opacity = String(1 - smooth(hk * 1.15)); H.style.visibility = hk > 0.95 ? "hidden" : "visible";
    for (let i = 0; i < N; i++) {
      const el = objs.current[i], cap = caps.current[i]; if (!el || !cap) continue;
      const d = i - s, a = Math.abs(d), off = a > 1.5;
      el.style.visibility = off ? "hidden" : "visible";
      const cd = clamp(1 - (a - 0.13) / 0.22); cap.style.opacity = String(cd); cap.style.transform = `translate3d(${d * w * 0.16}px,0,0)`;
      if (off) continue;
      // Slow near the top of the arc, quick at the edges.
      const u = Math.sign(d) * Math.pow(a, w < 760 ? 1.32 : 1.5), th = u * Math.asin(clamp((g.edge[i] || w / 2) / g.arc.X, 0, 0.97));
      const x = Math.sin(th) * g.arc.X, yy = g.arc.top + g.arc.Y * (1 - Math.cos(th)), sc = (g.fit[i] || 1) * (1 - 0.4 * smooth(Math.abs(u)));
      el.style.transform = `translate3d(${x.toFixed(2)}px,${yy.toFixed(2)}px,0) rotate(${(th * 20).toFixed(3)}deg) scale(${sc.toFixed(4)})`;
      el.style.zIndex = String(10 - Math.round(a * 4));
    }
    const R = rail.current!; const show = clamp((s + 0.7) / 0.3) * clamp((N - 0.45 - s) / 0.25); R.style.opacity = String(show); R.style.visibility = show < 0.02 ? "hidden" : "visible";
    const at = clamp(Math.round(s), 0, N - 1); if (at !== now.current) { now.current = at; [...R.children].forEach((b, i) => i === at ? b.setAttribute("aria-current", "true") : b.removeAttribute("aria-current")); }
  }, !still);

  const jump = (i: number) => { const vh = innerHeight; scrollTo({ top: box.current!.offsetTop + HERO * vh + i * stepOf(vh), behavior: "smooth" }); };
  const list = useMemo(() => ITEMS, []);
  return (
    <section ref={box} className="pass" aria-label="Plane Alerts" style={{ "--n": N } as React.CSSProperties}>
      <span id="pass" className="pass-anchor" />
      <div className="pass-pin">
        <canvas ref={cv} className="pass-air" aria-hidden />
        <div className="pass-hero" ref={hero}><div className="pass-copy" ref={copy}>
          <h1><span><i>Your sky has</i></span> <span><i>a timetable.</i></span></h1>
          <p>Plane Alerts follows live air traffic, works out which aircraft will pass close to you, and tells your phone a few minutes ahead.</p>
          <div className="acts"><Link className="btn ink lg" to={signedIn ? "/app" : "/auth?mode=register"}>{signedIn ? "Open the app" : "Get alerts"}</Link><button type="button" className="btn line lg" onClick={(e) => void openDoors(e.currentTarget, () => nav("/developers"))}>Use the API</button></div>
        </div></div>
        <ol className="objs" aria-hidden={still ? undefined : true}>{list.map((o, i) => <li key={o.id} ref={(e) => { objs.current[i] = e; }}><div className="obj">{o.el}</div>{still ? <div className="cap"><h2>{o.h}</h2><p>{o.p}</p></div> : null}</li>)}</ol>
        {still ? null : <><div className="caps">{list.map((o, i) => <div key={o.id} className="cap" ref={(e) => { caps.current[i] = e; }}><h2>{o.h}</h2><p>{o.p}</p></div>)}</div>
          <nav className="pass-rail" ref={rail} aria-label="What you get">{list.map((o, i) => <button key={o.id} type="button" onClick={() => jump(i)}>{o.tab}</button>)}</nav></>}
      </div>
    </section>
  );
}
