import { useEffect, useRef, useSyncExternalStore } from "react";

const mq = typeof matchMedia === "function" ? matchMedia("(prefers-reduced-motion: reduce)") : null;
export const useStill = () => useSyncExternalStore((f) => { mq?.addEventListener("change", f); return () => mq?.removeEventListener("change", f); }, () => Boolean(mq?.matches), () => false);
export const clamp = (v: number, a = 0, b = 1) => Math.max(a, Math.min(b, v));
export const mix = (a: number, b: number, t: number) => a + (b - a) * t;
export const smooth = (t: number) => { const x = clamp(t); return x * x * (3 - 2 * x); };

/** Calls `paint` with how far (px) the element's top has gone past the top of the window, eased so wheel steps do not show. */
export function useScrub(ref: React.RefObject<HTMLElement | null>, paint: (y: number, vh: number) => void, on = true) {
  const fn = useRef(paint); fn.current = paint;
  useEffect(() => {
    const el = ref.current; if (!on || !el) return;
    let raf = 0, cur = NaN, near = true;
    const target = () => -el.getBoundingClientRect().top;
    const tick = () => {
      raf = 0;
      const t = target();
      cur = Number.isNaN(cur) || Math.abs(t - cur) > innerHeight * 1.6 ? t : cur + (t - cur) * 0.22;
      if (Math.abs(t - cur) < 0.3) cur = t;
      fn.current(cur, innerHeight);
      if (cur !== t) raf = requestAnimationFrame(tick);
    };
    const kick = () => { if (!raf && near) raf = requestAnimationFrame(tick); };
    const size = () => { cur = NaN; near = true; kick(); };
    const io = new IntersectionObserver(([e]) => { near = e.isIntersecting; if (near) kick(); }, { rootMargin: "30% 0px" });
    io.observe(el); const ro = new ResizeObserver(size); ro.observe(el);
    addEventListener("scroll", kick, { passive: true }); addEventListener("resize", size); kick();
    return () => { io.disconnect(); ro.disconnect(); removeEventListener("scroll", kick); removeEventListener("resize", size); cancelAnimationFrame(raf); };
  }, [ref, on]);
}
