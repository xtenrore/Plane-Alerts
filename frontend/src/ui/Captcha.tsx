import { useEffect, useImperativeHandle, useRef, forwardRef } from "react";

interface Turnstile { render: (el: HTMLElement, o: Record<string, unknown>) => string; reset: (id: string) => void; remove: (id: string) => void }
const w = window as unknown as { turnstile?: Turnstile };
const SRC = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
let loading: Promise<void> | null = null;
const load = () => (loading ??= new Promise<void>((done, fail) => { if (w.turnstile) { done(); return; } const s = document.createElement("script"); s.src = SRC; s.async = true; s.onload = () => done(); s.onerror = () => { loading = null; s.remove(); fail(new Error("blocked")); }; document.head.append(s); }));
export interface CaptchaHandle { /** The proof for one request, or an empty text when the check does not work here. */ take: () => Promise<string> }

/** Cloudflare's check, invisible unless it wants a click. Each proof is good for one request, so a new one is fetched after that. */
export const Captcha = forwardRef<CaptchaHandle, { siteKey: string }>(function Captcha({ siteKey }, out) {
  const box = useRef<HTMLDivElement>(null), id = useRef(""), token = useRef(""), waiting = useRef<((t: string) => void)[]>([]);
  const give = (t: string) => { token.current = t; if (t || !id.current) { waiting.current.forEach((f) => f(t)); waiting.current = []; } };
  useEffect(() => {
    let on = true; const dark = document.documentElement.dataset.theme || "auto";
    load().then(() => { if (!on || !box.current || !w.turnstile) return; id.current = w.turnstile.render(box.current, { sitekey: siteKey, theme: dark, size: "flexible", appearance: "interaction-only", callback: give, "expired-callback": () => give(""), "error-callback": () => { waiting.current.forEach((f) => f("")); waiting.current = []; return true; } }); }).catch(() => give(""));
    return () => { on = false; if (id.current) w.turnstile?.remove(id.current); id.current = ""; };
  }, [siteKey]);
  useImperativeHandle(out, () => ({
    take: () => new Promise<string>((done) => {
      const use = (t: string) => { clearTimeout(late); token.current = ""; if (id.current) setTimeout(() => id.current && w.turnstile?.reset(id.current), 0); done(t); }, late = window.setTimeout(() => { waiting.current = waiting.current.filter((f) => f !== use); done(""); }, 20_000);
      if (token.current) use(token.current); else waiting.current.push(use);
    }),
  }), []);
  return <div ref={box} className="captcha" />;
});
