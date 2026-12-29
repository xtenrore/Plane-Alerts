import { useEffect, useImperativeHandle, useRef, useState, forwardRef } from "react";
import { Button, Note } from "./kit";

interface Turnstile { render: (el: HTMLElement, o: Record<string, unknown>) => string; reset: (id: string) => void; remove: (id: string) => void }
const w = window as unknown as { turnstile?: Turnstile };
const SRC = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
let loading: Promise<void> | null = null;
const load = () => (loading ??= new Promise<void>((done, fail) => { if (w.turnstile) { done(); return; } const s = document.createElement("script"); s.src = SRC; s.async = true; s.onload = () => done(); s.onerror = () => { loading = null; s.remove(); fail(new Error("blocked")); }; document.head.append(s); }));
export interface CaptchaHandle { /** The proof for one request, or an empty text when the check does not work here. */ take: () => Promise<string> }

/** Cloudflare's check. It is always shown, so that a device where it does not work says so. Each proof is good for one request, so a new one is fetched after that. */
export const Captcha = forwardRef<CaptchaHandle, { siteKey: string }>(function Captcha({ siteKey }, out) {
  const box = useRef<HTMLDivElement>(null), id = useRef(""), token = useRef(""), waiting = useRef<((t: string) => void)[]>([]), [broken, setBroken] = useState(false), [round, setRound] = useState(0);
  const give = (t: string) => { token.current = t; if (t) setBroken(false); if (t || !id.current) { waiting.current.forEach((f) => f(t)); waiting.current = []; } };
  useEffect(() => {
    let on = true; const fail = () => { if (!on) return; token.current = ""; setBroken(true); waiting.current.forEach((f) => f("")); waiting.current = []; }, slow = window.setTimeout(() => { if (!token.current && !id.current) fail(); }, 15_000), dark = document.documentElement.dataset.theme || "auto";
    load().then(() => { if (!on || !box.current || !w.turnstile) return; id.current = w.turnstile.render(box.current, { sitekey: siteKey, theme: dark, size: "flexible", appearance: "always", callback: give, "expired-callback": () => give(""), "error-callback": () => { fail(); return true; }, "unsupported-callback": fail }); }).catch(fail);
    return () => { on = false; clearTimeout(slow); if (id.current) w.turnstile?.remove(id.current); id.current = ""; };
  }, [siteKey, round]);
  useImperativeHandle(out, () => ({
    take: () => new Promise<string>((done) => {
      const use = (t: string) => { clearTimeout(late); token.current = ""; if (id.current) setTimeout(() => id.current && w.turnstile?.reset(id.current), 0); done(t); }, late = window.setTimeout(() => { waiting.current = waiting.current.filter((f) => f !== use); done(""); }, 20_000);
      if (token.current) use(token.current); else waiting.current.push(use);
    }),
  }), []);
  return <>
    <div ref={box} className="captcha" />
    {broken ? <Note tone="warn">The check that you are a person does not load here. Turn off ad blockers or a VPN for this page, or open it in another browser. <Button variant="bare" onClick={() => { setBroken(false); setRound((n) => n + 1); }}>Try the check again</Button></Note> : null}
  </>;
});
