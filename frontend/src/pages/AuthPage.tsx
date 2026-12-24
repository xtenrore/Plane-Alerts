import React, { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowRight } from "lucide-react";
import { ApiError, apiPost } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { errText } from "@/lib/format";
import { useStill } from "@/lib/scrub";
import { Brand, Button, Input, Note } from "@/ui/kit";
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
const safe = (raw: string) => (/^\/(app|summaries|settings|admin-v7)(?=[/?#]|$)/.test(raw) ? raw : "/app");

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
  const [f, setF] = useState({ identifier: "", email: "", username: "", display: "", password: "", invite: "", code: "", next: "" });
  const [busy, setBusy] = useState(false), [error, setError] = useState(""), [notice, setNotice] = useState("");
  const target = useRef(safe(params.get("next") || ""));
  const set = (k: keyof typeof f) => (v: string) => setF((p) => ({ ...p, [k]: v }));
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";

  useEffect(() => { if (user) nav(target.current, { replace: true }); }, [user, nav]);
  useEffect(() => { if (config?.needs_initial_owner_setup) setMode("bootstrap"); }, [config]);
  useEffect(() => { document.title = `${COPY[mode].h.replace(/\.$/, "")} · Plane Alerts`; }, [mode]);
  const go = (m: Mode, note = "") => { setMode(m); setError(""); setNotice(note); };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault(); setBusy(true); setError("");
    try {
      if (mode === "login") {
        try { await apiPost("/api/v7/auth/login", { identifier: f.identifier.trim(), password: f.password }); }
        catch (err) {
          const d = err instanceof ApiError ? (err.detail as { code?: string; email?: string } | undefined) : undefined;
          if (d && typeof d === "object" && d.code === "email_not_verified") { set("email")(d.email || f.identifier); go("verify", "Your email still needs verifying. Use the code we sent, or ask for a new one."); return; }
          throw err;
        }
        await refresh();
      } else if (mode === "register") {
        const r = await apiPost<{ status: string }>("/api/v7/auth/register", { email: f.email, username: f.username, password: f.password, display_name: f.display || f.username, timezone: tz, invite_code: f.invite });
        if (r.status === "verification_required") go("verify"); else await refresh();
      } else if (mode === "verify") { await apiPost("/api/v7/auth/verify-email", { email: f.email, code: f.code.trim() }); await refresh(); }
      else if (mode === "forgot") { await apiPost("/api/v7/auth/forgot-password", { email: f.email }); go("reset", "If that email has an account, a code is on its way."); }
      else if (mode === "reset") { await apiPost("/api/v7/auth/reset-password", { email: f.email, code: f.code.trim(), new_password: f.next }); setF((p) => ({ ...p, identifier: p.email, password: "", code: "", next: "" })); go("login", "Password changed. Sign in with the new one."); }
      else { target.current = "/admin-v7"; await apiPost("/api/v7/auth/bootstrap-owner", { email: f.email, username: f.username, password: f.password, display_name: f.display || f.username, timezone: tz }); await refresh(); }
    } catch (err) { setError(errText(err, "That did not work. Try again.")); } finally { setBusy(false); }
  };
  const resend = async () => {
    setBusy(true); setError(""); setNotice("");
    try { await apiPost("/api/v7/auth/resend-code", { email: f.email }); setNotice("A new code is on its way."); } catch (err) { setError(errText(err, "Could not send a new code.")); } finally { setBusy(false); }
  };
  const closed = mode === "register" && config && !config.public_signups_enabled && !config.invite_only_mode;
  const code = <Input label="Six-digit code" value={f.code} onChange={(v) => set("code")(v.replace(/\D/g, "").slice(0, 6))} inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{6}" required code className="in code otp" />;
  const email = <Input label="Email" type="email" value={f.email} onChange={set("email")} autoComplete="email" required />;
  return (
    <div className="auth ld">
      <Air />
      <main className="auth-main">
        <Link to="/" className="brand"><Brand /></Link>
        <form onSubmit={(e) => void submit(e)} key={mode}>
          <h1>{COPY[mode].h}</h1><p className="lead">{COPY[mode].p}</p>
          {pathname === "/setup" && config && !config.needs_initial_owner_setup && mode === "login" ? <Note>This server already has an owner. Sign in with that account.</Note> : null}
          {config?.maintenance_mode ? <Note tone="warn">{config.maintenance_message || "The server is in maintenance. Sign-ups are paused."}</Note> : null}
          {error ? <Note tone="bad">{error}</Note> : null}{notice ? <Note tone="go">{notice}</Note> : null}
          {closed ? <Note>New accounts are switched off on this server.</Note> : null}
          {mode === "login" ? <><Input label="Email or username" value={f.identifier} onChange={set("identifier")} autoComplete="username" autoCapitalize="none" required /><Input label="Password" type="password" value={f.password} onChange={set("password")} autoComplete="current-password" required /></> : null}
          {mode === "register" || mode === "bootstrap" ? <>{email}<Input label="Username" value={f.username} onChange={set("username")} autoComplete="username" autoCapitalize="none" hint="3 to 32 letters, numbers, dots or dashes." required /><Input label="Name shown to others (optional)" value={f.display} onChange={set("display")} autoComplete="name" /><Input label="Password" type="password" value={f.password} onChange={set("password")} autoComplete="new-password" minLength={8} hint="At least 8 characters." required />
            {mode === "register" && config?.invite_only_mode ? <Input label="Invite code" value={f.invite} onChange={(v) => set("invite")(v.toUpperCase())} code placeholder="PA-XXXX-XXXX-XXXX" required /> : null}</> : null}
          {mode === "forgot" ? email : null}{mode === "verify" ? <>{email}{code}</> : null}{mode === "reset" ? <>{email}{code}<Input label="New password" type="password" value={f.next} onChange={set("next")} autoComplete="new-password" minLength={8} required /></> : null}
          <Button type="submit" variant="sign" size="lg" wide busy={busy} disabled={Boolean(closed)}>{COPY[mode].go}{busy ? null : <ArrowRight aria-hidden />}</Button>
          <div className="auth-links">
            {mode === "login" ? <><button type="button" onClick={() => go("register")}>Create an account</button><button type="button" onClick={() => go("forgot")}>Forgot password</button></> : null}
            {mode === "verify" ? <button type="button" onClick={() => void resend()} disabled={busy || !f.email}>Send a new code</button> : null}
            {mode !== "login" && mode !== "bootstrap" ? <button type="button" onClick={() => go("login")}>Back to sign in</button> : null}
          </div>
        </form>
      </main>
    </div>
  );
}
