import React, { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowRight, CheckCircle, Lock01, Mail01, Plane, ShieldTick } from "@untitledui/icons";
import { ApiError, apiPost } from "@/utils/api-client";
import { useAuth } from "@/providers/auth-context";
import { Badge, Button, Card } from "@/components/base/ui-primitives";

type AuthMode = "login" | "register" | "verify" | "forgot" | "reset" | "bootstrap";

export function AuthPage() {
  const { user, config, refresh } = useAuth();
  const navigate = useNavigate();
  const [params] = useSearchParams();

  const [mode, setMode] = useState<AuthMode>(() => {
    const q = params.get("mode");
    if (q === "register") return "register";
    if (q === "forgot") return "forgot";
    return "login";
  });

  const [identifier, setIdentifier] = useState("");
  const [email, setEmail] = useState("");
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [code, setCode] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const detectedTz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const rawNext = params.get("next") || "";
  const safeNext =
    rawNext.startsWith("/app") ||
    rawNext.startsWith("/summaries") ||
    rawNext.startsWith("/settings") ||
    rawNext.startsWith("/admin-v7")
      ? rawNext
      : "/app";
  const postAuthTargetRef = useRef<string>(safeNext);

  useEffect(() => {
    if (user) {
      navigate(postAuthTargetRef.current || "/app", { replace: true });
    }
  }, [user, navigate]);

  useEffect(() => {
    if (config?.needs_initial_owner_setup) {
      setMode("bootstrap");
    }
  }, [config]);

  const handleBootstrap = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      postAuthTargetRef.current = "/admin-v7";
      await apiPost("/api/v7/auth/bootstrap-owner", {
        email,
        username,
        password,
        display_name: displayName || username,
        timezone: detectedTz,
      });
      await refresh();
      navigate("/admin-v7", { replace: true });
    } catch (err) {
      postAuthTargetRef.current = "/app";
      setError(err instanceof Error ? err.message : "Owner bootstrap failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await apiPost("/api/v7/auth/login", { identifier, password });
      await refresh();
      navigate(postAuthTargetRef.current || "/app", { replace: true });
    } catch (err) {
      if (err instanceof ApiError && err.detail && typeof err.detail === "object") {
        const det = err.detail as { code?: string; email?: string; message?: string };
        if (det.code === "email_not_verified") {
          setEmail(det.email || identifier);
          setMode("verify");
          setNotice("Enter the 6-digit verification code sent to your email address.");
          return;
        }
      }
      setError(err instanceof Error ? err.message : "Sign in failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleRegister = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await apiPost<{ status: string; message?: string }>("/api/v7/auth/register", {
        email,
        username,
        password,
        display_name: displayName || username,
        timezone: detectedTz,
        invite_code: inviteCode,
      });
      if (res.status === "verification_required") {
        setMode("verify");
        setNotice(res.message || "Enter the 6-digit code sent to your email.");
      } else {
        await refresh();
        navigate("/app", { replace: true });
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Registration failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleVerify = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await apiPost("/api/v7/auth/verify-email", { email, code: code.trim() });
      await refresh();
      navigate("/app", { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Verification failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleResend = async () => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await apiPost<{ message?: string }>("/api/v7/auth/resend-code", { email });
      setNotice(res.message || "A fresh 6-digit code was sent.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not resend code.");
    } finally {
      setBusy(false);
    }
  };

  const handleForgot = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const res = await apiPost<{ message?: string }>("/api/v7/auth/forgot-password", { email });
      setMode("reset");
      setNotice(res.message || "Check your inbox for your 6-digit password reset code.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not request reset.");
    } finally {
      setBusy(false);
    }
  };

  const handleReset = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await apiPost("/api/v7/auth/reset-password", {
        email,
        code: code.trim(),
        new_password: newPassword,
      });
      setMode("login");
      setIdentifier(email);
      setPassword("");
      setNotice("Password updated and prior sessions revoked. Sign in with your new password.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Reset failed.");
    } finally {
      setBusy(false);
    }
  };

  const inputCls =
    "mt-1.5 w-full rounded-xl border border-[#243754] bg-[#091121] px-3.5 py-2.5 text-sm text-[#eef4fb] placeholder-[#607a99] focus:border-[#38bdf8] focus:outline-none";

  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-[#080d18] px-4 py-12">
      <Link to="/" className="mb-6 flex items-center gap-2.5 text-[#eef4fb] no-underline">
        <span className="flex size-9 items-center justify-center rounded-xl border border-[#243c5e] bg-[#0f1c31]">
          <Plane className="size-4 text-[#38bdf8]" aria-hidden="true" />
        </span>
        <span className="font-display text-lg font-bold">Plane Alerts</span>
        <Badge tone="brand">v{config?.version || "7.2"}</Badge>
      </Link>

      <Card className="w-full max-w-md border-[#223554] bg-[#0d1526] p-6 sm:p-7">
        {config?.maintenance_mode ? (
          <div className="mb-4 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-200">
            {config.maintenance_message || "Maintenance mode is active."}
          </div>
        ) : null}

        {error ? (
          <div className="mb-4 rounded-xl border border-rose-500/40 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-200">
            {error}
          </div>
        ) : null}

        {notice ? (
          <div className="mb-4 flex items-start gap-2 rounded-xl border border-emerald-500/35 bg-emerald-500/10 px-3.5 py-2.5 text-xs text-emerald-200">
            <CheckCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>{notice}</span>
          </div>
        ) : null}

        {mode === "bootstrap" ? (
          <form onSubmit={handleBootstrap} className="space-y-4">
            <div className="flex items-center gap-2 text-[#38bdf8]">
              <ShieldTick className="size-5" aria-hidden="true" />
              <span className="font-mono text-xs font-semibold uppercase tracking-wider">First-Run Setup</span>
            </div>
            <h1 className="font-display text-2xl font-bold text-[#eef4fb]">Create Owner Account</h1>
            <p className="text-xs text-[#9cb3cc]">
              Passwords are Argon2id-hashed in local SQLite and sessions live strictly in HttpOnly cookies.
            </p>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">Owner Email</label>
              <input className={inputCls} type="email" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@xtenrore.com" />
            </div>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">Username</label>
              <input className={inputCls} required value={username} onChange={(e) => setUsername(e.target.value)} placeholder="xtenrore" />
            </div>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">Password (min 8 chars)</label>
              <input className={inputCls} type="password" required minLength={8} value={password} onChange={(e) => setPassword(e.target.value)} />
            </div>
            <Button type="submit" disabled={busy} className="w-full" size="lg">
              {busy ? "Creating Owner..." : "Create Owner & Enter Admin"}
              <ArrowRight className="size-4" aria-hidden="true" />
            </Button>
          </form>
        ) : null}

        {mode === "login" ? (
          <form onSubmit={handleLogin} className="space-y-4">
            <h1 className="font-display text-2xl font-bold text-[#eef4fb]">Sign in to Plane Alerts</h1>
            <p className="text-xs text-[#9cb3cc]">
              Secured with Argon2id + HttpOnly SQL sessions. Never stored in browser storage.
            </p>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">Email or Username</label>
              <input
                className={inputCls}
                required
                autoComplete="username"
                value={identifier}
                onChange={(e) => setIdentifier(e.target.value)}
                placeholder="you@example.com or handle"
              />
            </div>
            <div>
              <div className="flex items-center justify-between">
                <label className="text-xs font-medium text-[#b9cde3]">Password</label>
                <button
                  type="button"
                  onClick={() => { setMode("forgot"); setError(""); setNotice(""); }}
                  className="text-xs text-[#38bdf8] hover:underline cursor-pointer"
                >
                  Forgot password?
                </button>
              </div>
              <input
                className={inputCls}
                type="password"
                required
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>
            <Button type="submit" disabled={busy} className="w-full" size="lg">
              <Lock01 className="size-4" aria-hidden="true" />
              {busy ? "Signing in..." : "Sign in"}
            </Button>
            {config?.public_signups_enabled || config?.invite_only_mode ? (
              <p className="text-center text-xs text-[#9cb3cc]">
                New spotter?{" "}
                <button
                  type="button"
                  onClick={() => { setMode("register"); setError(""); setNotice(""); }}
                  className="font-semibold text-[#38bdf8] hover:underline cursor-pointer"
                >
                  Create an account
                </button>
              </p>
            ) : null}
          </form>
        ) : null}

        {mode === "register" ? (
          <form onSubmit={handleRegister} className="space-y-4">
            <h1 className="font-display text-2xl font-bold text-[#eef4fb]">Create your account</h1>
            <p className="text-xs text-[#9cb3cc]">
              {config?.require_email_verification
                ? "We'll email a 6-digit verification code to confirm your address."
                : "Instant access to native mobile push & daily rare-plane summaries."}
            </p>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">Email</label>
              <input className={inputCls} type="email" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@gmail.com" />
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="text-xs font-medium text-[#b9cde3]">Username</label>
                <input className={inputCls} required value={username} onChange={(e) => setUsername(e.target.value)} placeholder="spotter01" />
              </div>
              <div>
                <label className="text-xs font-medium text-[#b9cde3]">Display Name</label>
                <input className={inputCls} value={displayName} onChange={(e) => setDisplayName(e.target.value)} placeholder="Optional" />
              </div>
            </div>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">Password (min 8 chars)</label>
              <input className={inputCls} type="password" required minLength={8} value={password} onChange={(e) => setPassword(e.target.value)} />
            </div>
            {config?.invite_only_mode ? (
              <div>
                <label className="text-xs font-medium text-[#b9cde3]">Invite Code (Required)</label>
                <input className={inputCls} required value={inviteCode} onChange={(e) => setInviteCode(e.target.value)} placeholder="PA-XXXX-XXXX-XXXX" />
              </div>
            ) : null}
            <div className="text-[11px] text-[#7d95b2]">Detected timezone: <span className="font-mono text-[#c5d6e9]">{detectedTz}</span></div>
            <Button type="submit" disabled={busy} className="w-full" size="lg">
              {busy ? "Creating account..." : "Create Account"}
              <ArrowRight className="size-4" aria-hidden="true" />
            </Button>
            <p className="text-center text-xs text-[#9cb3cc]">
              Already registered?{" "}
              <button type="button" onClick={() => { setMode("login"); setError(""); }} className="font-semibold text-[#38bdf8] hover:underline cursor-pointer">
                Sign in
              </button>
            </p>
          </form>
        ) : null}

        {mode === "verify" ? (
          <form onSubmit={handleVerify} className="space-y-4">
            <div className="flex items-center gap-2 text-[#38bdf8]">
              <Mail01 className="size-5" aria-hidden="true" />
              <span className="font-mono text-xs font-semibold uppercase tracking-wider">6-Digit Verification</span>
            </div>
            <h1 className="font-display text-2xl font-bold text-[#eef4fb]">Verify your email</h1>
            <p className="text-xs text-[#9cb3cc]">Enter the 6-digit code sent to <strong className="text-[#eef4fb]">{email}</strong>.</p>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">Email</label>
              <input className={inputCls} type="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
            </div>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">6-Digit Code</label>
              <input
                className={`${inputCls} text-center font-mono text-xl tracking-[0.4em]`}
                inputMode="numeric"
                maxLength={6}
                required
                value={code}
                onChange={(e) => setCode(e.target.value.replace(/\D/g, "").slice(0, 6))}
                placeholder="000000"
              />
            </div>
            <Button type="submit" disabled={busy || code.length !== 6} className="w-full" size="lg">
              {busy ? "Verifying..." : "Verify & Sign In"}
            </Button>
            <div className="flex items-center justify-between text-xs">
              <button type="button" onClick={() => void handleResend()} disabled={busy} className="text-[#38bdf8] hover:underline cursor-pointer">
                Resend code
              </button>
              <button type="button" onClick={() => setMode("login")} className="text-[#9cb3cc] hover:text-[#eef4fb] cursor-pointer">
                Back to sign in
              </button>
            </div>
          </form>
        ) : null}

        {mode === "forgot" ? (
          <form onSubmit={handleForgot} className="space-y-4">
            <h1 className="font-display text-2xl font-bold text-[#eef4fb]">Reset password</h1>
            <p className="text-xs text-[#9cb3cc]">We'll email a 6-digit password reset code and revoke prior sessions once updated.</p>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">Account Email</label>
              <input className={inputCls} type="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
            </div>
            <Button type="submit" disabled={busy} className="w-full" size="lg">
              {busy ? "Sending..." : "Send 6-Digit Reset Code"}
            </Button>
            <button type="button" onClick={() => setMode("login")} className="block w-full text-center text-xs text-[#9cb3cc] hover:text-[#eef4fb] cursor-pointer">
              Back to sign in
            </button>
          </form>
        ) : null}

        {mode === "reset" ? (
          <form onSubmit={handleReset} className="space-y-4">
            <h1 className="font-display text-2xl font-bold text-[#eef4fb]">Enter reset code</h1>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">6-Digit Code</label>
              <input
                className={`${inputCls} text-center font-mono text-xl tracking-[0.4em]`}
                inputMode="numeric"
                maxLength={6}
                required
                value={code}
                onChange={(e) => setCode(e.target.value.replace(/\D/g, "").slice(0, 6))}
                placeholder="000000"
              />
            </div>
            <div>
              <label className="text-xs font-medium text-[#b9cde3]">New Password (min 8 chars)</label>
              <input className={inputCls} type="password" required minLength={8} value={newPassword} onChange={(e) => setNewPassword(e.target.value)} />
            </div>
            <Button type="submit" disabled={busy || code.length !== 6} className="w-full" size="lg">
              {busy ? "Updating..." : "Update Password"}
            </Button>
          </form>
        ) : null}
      </Card>
    </div>
  );
}
