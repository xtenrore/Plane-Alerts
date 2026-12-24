import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiGet } from "@/lib/api";
import { errText } from "@/lib/format";

/** Loads one endpoint and keeps the last good answer while refreshing, so a failed poll never blanks the page. */
export function useResource<T>(url: string | null, every = 0) {
  const [data, setData] = useState<T | null>(null), [error, setError] = useState(""), [loading, setLoading] = useState(Boolean(url));
  const seq = useRef(0);
  const reload = useCallback(async () => {
    if (!url) return;
    const id = ++seq.current;
    try { const d = await apiGet<T>(url); if (id === seq.current) { setData(d); setError(""); } }
    catch (e) { if (id === seq.current) { setError(errText(e, "Could not load this.")); if (e instanceof ApiError && e.status === 401) window.dispatchEvent(new Event("pa-signed-out")); } }
    finally { if (id === seq.current) setLoading(false); }
  }, [url]);
  useEffect(() => {
    void reload();
    if (!every) return;
    const t = window.setInterval(() => { if (!document.hidden) void reload(); }, every);
    const vis = () => { if (!document.hidden) void reload(); };
    document.addEventListener("visibilitychange", vis);
    return () => { clearInterval(t); document.removeEventListener("visibilitychange", vis); };
  }, [reload, every]);
  return { data, setData, error, loading, reload };
}
export function useTick(ms: number) {
  const [now, set] = useState(Date.now());
  useEffect(() => { const t = window.setInterval(() => set(Date.now()), ms); return () => clearInterval(t); }, [ms]);
  return now;
}
