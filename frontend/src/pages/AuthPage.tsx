import React, { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowRight } from "lucide-react";
import { ApiError, apiPost } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { errText } from "@/lib/format";
import { useStill } from "@/lib/scrub";
import { Brand, Button, Input, Note } from "@/ui/kit";
import { Captcha, type CaptchaHandle } from "@/ui/Captcha";
import { Flow } from "./landing/flow";
import "./landing/landing.css";

type Mode = "login" | "register" | "verify" | "forgot" | "reset" | "bootstrap";
const COPY: Record<Mode, { h: string; p: string; go: string }> = {
  login: { h: "Welcome back.", p: "Sign in to see what is coming over.", go: "Sign in" },
  register: { h: "Watch your sky.", p: "An account keeps your places, aircraft and devices together. It is free.", go: "Create account" },
  verify: { h: "Check your email.", p: "We sent a six-digit code. Type it here to finish.", go: "Verify email" },
  forgot: { h: "Reset your password.", p: "Enter your account email and we will send a six-digit code.", go: "Send code" },
  reset: { h: "Choose a new password.", p: "Use the six-digit code from the email. You will be signed out everywhere else.", go: "Save new password" },
  bootstrap: { h: "Set up the owner.", p: "This server has no users yet. The first account runs it.", go: "Create owner account" },
};
/** What the server says beside its message: an unconfirmed email, no codes left for today, or simply full. */
type Trouble = { code?: string; email?: string; retry_at?: string | null; retry_after_s?: number };
const trouble = (e: unknown): Trouble => (e instanceof ApiError && e.detail && typeof e.detail === "object" ? (e.detail as Trouble) : {});
const clock = (iso: string) => { const d = new Date(iso), t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }); return d.toDateString() === new Date().toDateString() ? t : `tomorrow, ${t}`; };
const noCodes = (at: string) => `No more codes can be sent today. New ones go out from ${clock(at)} on.`;
type Delivery = { status: "sent" | "queued" | "failed"; retry_at?: string | null };

const safe = (raw: string) => (/^\/(app|summaries|settings|admin-v7)(?=[/?#]|$)/.test(raw) ? raw : "/app");

/** Seconds that count down to zero. */
function useCountdown(): [number, (seconds: number) => void] {
  const [left, setLeft] = useState(0);
  useEffect(() => { if (!left) return; const t = setTimeout(() => setLeft(left - 1), 1000); return () => clearTimeout(t); }, [left]);
  return [left, setLeft];
}

/** The front page's moving air, parted around two words. */
function Air() {
  const cv = useRef<HTMLCanvasElement>(null), word = useRef<HTMLParagraphElement>(null), still = useStill();
  useEffect(() => {
    const c = cv.current!, f = new Flow(c, still); let raf = 0, off = false;
    const loop = (ms: number) => { f.draw(ms, 0, { cx: 0, top: 0, X: 1, Y: 1 }); raf = still ? 0 : requestAnimationFrame(loop); };
    const size = () => {
      if (off || !c.clientWidth) return;
      const w = c.clientWidth, h = c.clientHeight, b = word.current!.getBoundingClientRect(), o = c.getBoundingClientRect(), small = h < 300;
      f.layout(w, h, { cx: w / 2, cy: b.top - o.top + b.height / 2, A: Math.min(w * 0.48, b.width * (small ? 0.72 : 0.68) + 20), B: b.height / 2 + (small ? 14 : 38) });
      if (still) { cancelAnimationFrame(raf); raf = requestAnimationFrame(loop); }
    };
    const ro = new ResizeObserver(size); ro.observe(c); size(); void document.fonts?.ready.then(size); raf = requestAnimationFrame(loop);
    return () => { off = true; cancelAnimationFrame(raf); ro.disconnect(); };
  }, [still]);
  return <div className="auth-air" aria-hidden><canvas ref={cv} /><p ref={word}>Look up.</p></div>;
}

export function AuthPage() {
  const { user, config, refresh } = useAuth(), nav = useNavigate(), [params] = useSearchParams(), { pathname } = useLocation();
  const [mode, setMode] = useState<Mode>(() => { const q = params.get("mode"); return q === "register" || q === "forgot" ? q : "login"; });
  const [f, setF] = useState({ identifier: "", email: "", username: "", display: "", password: "", invite: "", code: "", next: "", setup: "" });
  const [busy, setBusy] = useState(false), [error, setError] = useState(""), [notice, setNotice] = useState("");
  const [codeSent, setCodeSent] = useState(true), [askSetup, setAskSetup] = useState(false);
  const [line, setLine] = useCountdown(), [cool, setCool] = useCountdown(), waiting = useRef(false), form = useRef<HTMLFormElement>(null);
  const target = useRef(safe(params.get("next") || ""));
  const set = (k: keyof typeof f) => (v: string) => setF((p) => ({ ...p, [k]: v }));
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";

  useEffect(() => { if (user) nav(target.current, { replace: true }); }, [user, nav]);
  useEffect(() => { if (config?.needs_initial_owner_setup) setMode("bootstrap"); }, [config]);
  useEffect(() => { document.title = `${COPY[mode].h.replace(/\.$/, "")} · Plane Alerts`; }, [mode]);
  // The server was full. The form is sent again by itself when the countdown ends.
  useEffect(() => { if (waiting.current && !line) { waiting.current = false; form.current?.requestSubmit(); } }, [line]);
  const go = (m: Mode, note = "", bad = "") => { waiting.current = false; setLine(0); setMode(m); setError(bad); setNotice(note); };
  const told = (d: Delivery | undefined, text: string): [string, string] => {
    setCodeSent(d?.status !== "failed"); setCool(d?.status === "failed" ? 0 : 60);
    return d?.status === "failed" ? ["", d.retry_at ? noCodes(d.retry_at) : text] : [d?.status === "queued" ? "Your code is on its way. Right now that can take a few minutes." : "", ""];
  };
  const explain = (err: unknown, fallback: string) => { const t = trouble(err); return t.code === "no_code" && t.retry_at ? noCodes(t.retry_at) : errText(err, fallback); };

  const guarded = Boolean(config?.captcha_site_key) && (mode === "login" || mode === "register" || mode === "forgot"), check = useRef<CaptchaHandle>(null);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault(); setBusy(true); setError("");
    try {
      const proof = guarded ? await check.current?.take() : undefined;
      if (mode === "login") {
        try { await apiPost("/api/v7/auth/login", { identifier: f.identifier.trim(), password: f.password }, proof); }
        catch (err) {
          const d = trouble(err);
          if (d.code === "email_not_verified") { set("email")(d.email || f.identifier); setCodeSent(false); go("verify", "Your email still needs verifying. Use the code we sent, or ask for a new one."); return; }
          throw err;
        }
        await refresh();
      } else if (mode === "register") {
        const r = await apiPost<{ status: string; message?: string; email_delivery?: Delivery }>("/api/v7/auth/register", { email: f.email, username: f.username, password: f.password, display_name: f.display || f.username, timezone: tz, invite_code: f.invite }, proof);
        if (r.status === "verification_required") go("verify", ...told(r.email_delivery, r.message || "")); else await refresh();
      } else if (mode === "verify") { await apiPost("/api/v7/auth/verify-email", { email: f.email, code: f.code.trim(), password: f.password }); await refresh(); }
      else if (mode === "forgot") { await apiPost("/api/v7/auth/forgot-password", { email: f.email }, proof); go("reset", "If that email has an account, a code is on its way."); }
      else if (mode === "reset") { await apiPost("/api/v7/auth/reset-password", { email: f.email, code: f.code.trim(), new_password: f.next }); setF((p) => ({ ...p, identifier: p.email, password: "", code: "", next: "" })); go("login", "Password changed. Sign in with the new one."); }
      else { target.current = "/admin-v7"; await apiPost("/api/v7/auth/bootstrap-owner", { email: f.email, username: f.username, password: f.password, display_name: f.display || f.username, timezone: tz, setup_code: f.setup.trim() }); await refresh(); }
    } catch (err) {
      const t = trouble(err);
      if (t.code === "captcha") check.current?.refused();
      if (t.code === "busy") { waiting.current = true; setLine(t.retry_after_s || 10); }
      else { if (t.code === "setup_code_needed") setAskSetup(true); setError(explain(err, "That did not work. Try again.")); }
    } finally { setBusy(false); }
  };
  const resend = async () => {
    setBusy(true); setError(""); setNotice("");
    try { await apiPost("/api/v7/auth/resend-code", { email: f.email }); setCodeSent(true); setCool(60); setNotice("A new code is on its way."); } catch (err) { setError(explain(err, "Could not send a new code.")); } finally { setBusy(false); }
  };
  const closed = mode === "register" && config && !config.public_signups_enabled && !config.invite_only_mode;
  const noMail = config?.email_codes && !config.email_codes.available && config.require_email_verification ? config.email_codes : null;
  const copy = mode === "verify" && !codeSent ? { ...COPY.verify, h: "One step left.", p: "Your account is saved. It needs the six-digit code from an email." } : COPY[mode];
  const code = <Input label="Six-digit code" value={f.code} onChange={(v) => set("code")(v.replace(/\D/g, "").slice(0, 6))} inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{6}" required code className="in code otp" />;
  const email = <Input label="Email" type="email" value={f.email} onChange={set("email")} autoComplete="email" required />;
  return (
    <div className="auth ld">
      <Air />
      <main className="auth-main">
        <Link to="/" className="brand"><Brand /></Link>
        <form ref={form} onSubmit={(e) => void submit(e)} key={mode}>
          <h1>{copy.h}</h1><p className="lead">{copy.p}</p>
          {pathname === "/setup" && config && !config.needs_initial_owner_setup && mode === "login" ? <Note>This server already has an owner. Sign in with that account.</Note> : null}
          {config?.maintenance_mode ? <Note tone="warn">{config.maintenance_message || "The server is in maintenance. Sign-ups are paused."}</Note> : null}
          {line ? <Note tone="warn">Many people are here right now. We try again for you in {line} s.</Note> : null}
          {error ? <Note tone="bad">{error}</Note> : null}{notice ? <Note tone="go">{notice}</Note> : null}
          {mode === "register" && noMail && !closed ? <Note tone="warn">{noMail.retry_at ? `${noCodes(noMail.retry_at)} You can sign up now and finish then.` : "This server cannot send emails yet, so a new account cannot be confirmed."}</Note> : null}
          {closed ? <Note>New accounts are switched off on this server.</Note> : null}
          {mode === "login" ? <><Input label="Email or username" value={f.identifier} onChange={set("identifier")} autoComplete="username" autoCapitalize="none" required /><Input label="Password" type="password" value={f.password} onChange={set("password")} autoComplete="current-password" required /></> : null}
          {mode === "register" || mode === "bootstrap" ? <>{email}<Input label="Username" value={f.username} onChange={set("username")} autoComplete="username" autoCapitalize="none" minLength={3} maxLength={32} hint="3 to 32 letters, numbers, dots or dashes." required /><Input label="Name shown to others (optional)" value={f.display} onChange={set("display")} autoComplete="name" /><Input label="Password" type="password" value={f.password} onChange={set("password")} autoComplete="new-password" minLength={8} hint="At least 8 characters." required />
            {mode === "register" && config?.invite_only_mode ? <Input label="Invite code" value={f.invite} onChange={(v) => set("invite")(v.toUpperCase())} code placeholder="PA-XXXX-XXXX-XXXX" required /> : null}
            {mode === "bootstrap" && (askSetup || config?.setup_code_needed) ? <Input label="Setup code" value={f.setup} onChange={(v) => set("setup")(v.toUpperCase())} code autoComplete="off" hint="You are not in the server's home network. The code is in the file setup-code.txt in its data folder." required /> : null}</> : null}
          {mode === "forgot" ? email : null}{mode === "verify" ? <>{email}{code}</> : null}{mode === "reset" ? <>{email}{code}<Input label="New password" type="password" value={f.next} onChange={set("next")} autoComplete="new-password" minLength={8} required /></> : null}
          {guarded ? <Captcha ref={check} siteKey={config!.captcha_site_key!} secondKey={config!.captcha_second_site_key} /> : null}
          <Button type="submit" variant="sign" size="lg" wide busy={busy || line > 0} disabled={Boolean(closed)}>{line ? "Waiting for a free place" : copy.go}{busy || line ? null : <ArrowRight aria-hidden />}</Button>
          {mode === "register" ? <p className="auth-legal">By creating an account you accept the <Link to="/terms">terms</Link>. The <Link to="/privacy">privacy policy</Link> says what we store.</p> : null}
          <div className="auth-links">
            {mode === "login" ? <><button type="button" onClick={() => go("register")}>Create an account</button><button type="button" onClick={() => go("forgot")}>Forgot password</button></> : null}
            {mode === "verify" ? <button type="button" onClick={() => void resend()} disabled={busy || !f.email || cool > 0}>{cool ? `Send a new code in ${cool} s` : "Send a new code"}</button> : null}
            {mode !== "login" && mode !== "bootstrap" ? <button type="button" onClick={() => go("login")}>Back to sign in</button> : null}
          </div>
        </form>
      </main>
    </div>
  );
}
