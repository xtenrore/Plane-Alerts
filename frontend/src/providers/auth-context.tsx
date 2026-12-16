import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { apiGet, apiPost } from "@/utils/api-client";

export interface V7User {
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
  public_signups_enabled: boolean;
  require_email_verification: boolean;
  invite_only_mode: boolean;
  maintenance_mode: boolean;
  maintenance_message: string;
  read_only_lockdown: boolean;
  exposure_mode: string;
  authenticated: boolean;
}

interface AuthContextValue {
  user: V7User | null;
  config: AuthConfig | null;
  loading: boolean;
  connectedPushDevices: number;
  pairedNodes: number;
  refresh: () => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<V7User | null>(null);
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [connectedPushDevices, setConnectedPushDevices] = useState(0);
  const [pairedNodes, setPairedNodes] = useState(0);

  const refresh = useCallback(async () => {
    try {
      const cfg = await apiGet<AuthConfig>("/api/v7/auth/config");
      setConfig(cfg);
      if (cfg.authenticated) {
        const me = await apiGet<{
          user: V7User;
          connected_push_devices: number;
          paired_nodes: number;
        }>("/api/v7/auth/me");
        setUser(me.user);
        setConnectedPushDevices(me.connected_push_devices || 0);
        setPairedNodes(me.paired_nodes || 0);
      } else {
        setUser(null);
        setConnectedPushDevices(0);
        setPairedNodes(0);
      }
    } catch {
      setUser(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const logout = useCallback(async () => {
    try {
      await apiPost("/api/v7/auth/logout");
    } catch {
      // Ignore already-expired session
    }
    setUser(null);
    await refresh();
  }, [refresh]);

  return (
    <AuthContext.Provider
      value={{ user, config, loading, connectedPushDevices, pairedNodes, refresh, logout }}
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
