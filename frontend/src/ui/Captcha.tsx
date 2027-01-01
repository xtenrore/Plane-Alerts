import { useEffect, useImperativeHandle, useRef, useState, forwardRef } from "react";
import { RotateCw } from "lucide-react";
import { Button, Note } from "./kit";

interface Service { render: (el: HTMLElement, o: Record<string, unknown>) => string | number; reset: (id: string | number) => void; remove?: (id: string | number) => void; ready?: (f: () => void) => void }
type Kind = "first" | "second";
const w = window as unknown as { turnstile?: Service; grecaptcha?: Service };
const service = (k: Kind) => (k === "first" ? w.turnstile : w.grecaptcha);
const SRC: Record<Kind, string> = { first: "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit", second: "https://www.google.com/recaptcha/api.js?render=explicit" };
const loading: Partial<Record<Kind, Promise<void>>> = {};
// Google's script has to be waited for. Cloudflare's is complete once it has loaded, and its ready() throws when the script was added by code.
const load = (k: Kind) => (loading[k] ??= new Promise<void>((done, fail) => {
  const ready = () => { const s = service(k); if (!s) { delete loading[k]; fail(new Error("empty")); } else if (k === "second" && s.ready) s.ready(done); else done(); };
  if (service(k)) { ready(); return; }
  const s = document.createElement("script"); s.src = SRC[k]; s.async = true; s.onload = ready;
  s.onerror = () => { delete loading[k]; s.remove(); fail(new Error("blocked")); }; document.head.append(s);
}));
export interface CaptchaHandle {
  /** The proof for one request, or an empty text when no check works here. */
  take: () => Promise<string>;
  /** The server did not accept the proof. */
  refused: () => void;
}

/** Cloudflare's check, and Google's where that one does not work. It is always shown, so that a device where nothing works says so. Each proof is good for one request. */
export const Captcha = forwardRef<CaptchaHandle, { siteKey: string; secondKey?: string | null }>(function Captcha({ siteKey, secondKey }, out) {
  const box = useRef<HTMLDivElement>(null), again = useRef<() => void>(() => {}), token = useRef(""), taken = useRef<Kind | null>(null), waiting = useRef<((t: string) => void)[]>([]);
  const [kind, setKind] = useState<Kind>("first"), [broken, setBroken] = useState(false), [round, setRound] = useState(0);
  const answer = (t: string) => { waiting.current.forEach((f) => f(t)); waiting.current = []; };
  const next = () => { token.current = ""; if (kind === "first" && secondKey) setKind("second"); else { setBroken(true); answer(""); } };
  useEffect(() => {
    let on = true, id: string | number | null = null;
    const give = (t: string) => { if (!on) return; token.current = t && kind === "second" ? `recaptcha:${t}` : t; if (t) { setBroken(false); answer(token.current); } };
    const fail = () => { if (on) { on = false; next(); } };
    // A frame of our own for each try: Google's cannot be taken out of an element again, and a failed one must not stay on the page.
    const place = document.createElement("div"); box.current?.append(place);
    const slow = window.setTimeout(() => { if (!place.childElementCount) fail(); }, 15_000);
    load(kind).then(() => {
      if (!on) return;
      const theme = getComputedStyle(place).colorScheme === "dark" ? "dark" : "light"; // of the page around it, not of the device
      id = service(kind)!.render(place, kind === "first"
        ? { sitekey: siteKey, theme, size: "flexible", appearance: "always", callback: give, "expired-callback": () => give(""), "error-callback": () => { fail(); return true; }, "unsupported-callback": fail }
        : { sitekey: secondKey, theme, size: (box.current?.clientWidth ?? 400) < 304 ? "compact" : "normal", callback: give, "expired-callback": () => give(""), "error-callback": fail });
      again.current = () => { if (on && id !== null) service(kind)?.reset(id); };
    }).catch(fail);
    return () => { on = false; clearTimeout(slow); if (id !== null) service(kind)?.remove?.(id); again.current = () => {}; token.current = ""; place.remove(); };
  }, [siteKey, secondKey, kind, round]);
  useImperativeHandle(out, () => ({
    take: () => new Promise<string>((done) => {
      const use = (t: string) => {
        clearTimeout(late); token.current = ""; taken.current = !t ? null : t.startsWith("recaptcha:") ? "second" : "first";
        setTimeout(() => again.current(), 0); done(t);
      }, late = window.setTimeout(() => { waiting.current = waiting.current.filter((f) => f !== use); done(""); }, 20_000);
      if (token.current) use(token.current); else if (broken) use(""); else waiting.current.push(use);
    }),
    refused: () => { if (taken.current === "first" && secondKey) setKind("second"); },
  }), [broken, secondKey]);
  return <div className="captcha">
    <div ref={box} hidden={broken} />
    {broken ? <Note tone="warn">
      <b>The check that you are a person does not load</b>
      <p>Turn off ad blockers or a VPN for this page, or open it in another browser.</p>
      <Button size="sm" onClick={() => { setBroken(false); setKind("first"); setRound((n) => n + 1); }}><RotateCw aria-hidden />Try again</Button>
    </Note> : null}
  </div>;
});
