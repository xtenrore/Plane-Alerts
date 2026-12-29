import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { apiGet, apiPost, isPassing, pauseMs } from "@/lib/api";
import { passingText } from "@/lib/format";

export interface User {
  id: string;
  email: string;
  username: string;
  display_name: string;
  role: "owner" | "admin" | "user";
  is_verified: boolean;
  is_suspended: boolean;
  timezone: string;
  created_at: string;
  last_login_at: string | null;
}

export interface AuthConfig {
  version: string;
  needs_initial_owner_setup: boolean;
  setup_code_needed?: boolean;
  /** Whether a sign-in code can be emailed right now, and if not, from when on. */
  email_codes?: { available: boolean; retry_at: string | null };
  public_signups_enabled: boolean;
  require_email_verification: boolean;
  invite_only_mode: boolean;
  maintenance_mode: boolean;
  maintenance_message: string;
  read_only_lockdown: boolean;
  exposure_mode: string;
  authenticated: boolean;
  /** Set when sign-in is protected by Cloudflare Turnstile. */
  captcha_site_key?: string | null;
  /** Google's check, for devices where the first one does not work. */
  captcha_second_site_key?: string | null;
}

interface AuthContextValue {
  user: User | null;
  config: AuthConfig | null;
  loading: boolean;
  /** Set while the server cannot be asked who this is. */
  trouble: string;
  connectedPushDevices: number;
  pairedNodes: number;
  refresh: () => Promise<void>;
  logout: () => Promise<void>;
}

const untilOnlineOr = (ms: number) => new Promise<void>((done) => {
  const go = () => { clearTimeout(t); window.removeEventListener("online", go); done(); }, t = window.setTimeout(go, ms);
  window.addEventListener("online", go);
});

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [connectedPushDevices, setConnectedPushDevices] = useState(0);
  const [pairedNodes, setPairedNodes] = useState(0);
  const [trouble, setTrouble] = useState("");
  const asked = useRef(0);

  const ask = useCallback(async (mine: number) => {
    const cfg = await apiGet<AuthConfig>("/api/v7/auth/config");
    if (mine !== asked.current) return;
    setConfig(cfg);
    if (cfg.authenticated) {
      const me = await apiGet<{
        user: User;
        connected_push_devices: number;
        paired_nodes: number;
      }>("/api/v7/auth/me");
      if (mine !== asked.current) return;
      setUser(me.user);
      setConnectedPushDevices(me.connected_push_devices || 0);
      setPairedNodes(me.paired_nodes || 0);
    } else {
      setUser(null);
      setConnectedPushDevices(0);
      setPairedNodes(0);
    }
  }, []);

  /** Asks until there is an answer. A server that is away for a moment says nothing about who is signed in. */
  const refresh = useCallback(async () => {
    const mine = ++asked.current;
    for (let n = 0; ; n++) {
      try {
        await ask(mine);
        break;
      } catch (e) {
        if (mine !== asked.current) return;
        if (!isPassing(e)) { setUser(null); break; }
        setTrouble(passingText(e));
        await untilOnlineOr(pauseMs(n, e));
        if (mine !== asked.current) return;
      }
    }
    if (mine === asked.current) { setTrouble(""); setLoading(false); }
  }, [ask]);

  useEffect(() => {
    void refresh();
    const f = () => void refresh();
    window.addEventListener("pa-signed-out", f);
    return () => window.removeEventListener("pa-signed-out", f);
  }, [refresh]);

  const logout = useCallback(async () => {
    try {
      await apiPost("/api/v7/auth/logout");
    } catch (e) {
      // A sign-in that has ended already is fine. One the server was never told to end is not.
      if (isPassing(e)) throw e;
    }
    asked.current++; setUser(null);
    void refresh();
  }, [refresh]);

  return (
    <AuthContext.Provider
      value={{ user, config, loading, trouble, connectedPushDevices, pairedNodes, refresh, logout }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}
