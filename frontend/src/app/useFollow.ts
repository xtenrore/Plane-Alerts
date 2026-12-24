import { useEffect, useRef } from "react";
import { apiGet, apiPost } from "@/lib/api";
import { whereAmI } from "@/ui/MapPicker";
import type { Profile } from "./types";
/** Keeps the active profile on the user's position while the app is open. */
export function useFollow(p: Profile | undefined, onMoved: () => void) {
  const moved = useRef(onMoved); moved.current = onMoved;
  const id = p?.id, mode = p?.location_mode, every = Math.max(1, p?.location_interval_minutes || 5);
  useEffect(() => {
    if (!id || (mode !== "live" && mode !== "smart_15km") || !window.isSecureContext) return;
    let busy = false, stop = false;
    const tick = async () => {
      if (busy || document.hidden) return;
      busy = true;
      try {
        if (mode === "smart_15km" && !(await apiGet<{ should_pull_gps: boolean }>(`/api/v7/me/location/smart-check?profile_id=${id}`)).should_pull_gps) return;
        const g = await whereAmI(); if (stop) return;
        const r = await apiPost<{ updated_profile_coords: boolean }>("/api/v7/me/location/ping", { profile_id: id, latitude: g.coords.latitude, longitude: g.coords.longitude, accuracy_m: g.coords.accuracy });
        if (r.updated_profile_coords) moved.current();
      } catch { /* try again next time */ } finally { busy = false; }
    };
    void tick(); const t = window.setInterval(() => void tick(), mode === "live" ? every * 60_000 : 60_000);
    return () => { stop = true; clearInterval(t); };
  }, [id, mode, every]);
}
