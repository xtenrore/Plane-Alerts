import { useCallback, useEffect, useRef, useState } from "react";
import { apiGet, isPassing, pauseMs } from "@/lib/api";
import { errText, passingText } from "@/lib/format";

/** Loads one endpoint, again and again when `every` is set, and keeps the last good answer, so a failed try never blanks
 *  the page. Trouble that passes is tried again by itself, with growing pauses. */
export function useResource<T>(url: string | null, every = 0) {
  const [data, setData] = useState<T | null>(null), [error, setError] = useState("");
  const seq = useRef(0), fails = useRef(0), due = useRef(Infinity), timer = useRef(0);
  const reload = useCallback(async () => {
    if (!url) return;
    const id = ++seq.current; clearTimeout(timer.current); due.current = Infinity;
    let next = every;
    try {
      const d = await apiGet<T>(url); if (id !== seq.current) return;
      setData(d); setError(""); fails.current = 0;
    } catch (e) {
      if (id !== seq.current) return;
      const again = isPassing(e); setError(again ? passingText(e) : errText(e, "Could not load this."));
      if (again) next = pauseMs(fails.current++, e);
    }
    if (!next) return;
    due.current = Date.now() + next;
    timer.current = window.setTimeout(() => { if (!document.hidden) void reload(); }, next);
  }, [url, every]);
  useEffect(() => {
    fails.current = 0; void reload();
    const seen = () => { if (!document.hidden && Date.now() >= due.current) void reload(); }, online = () => { if (fails.current) void reload(); };
    document.addEventListener("visibilitychange", seen); addEventListener("online", online);
    return () => { seq.current++; clearTimeout(timer.current); document.removeEventListener("visibilitychange", seen); removeEventListener("online", online); };
  }, [reload]);
  return { data, setData, error, loading: data === null && !error, reload };
}
export function useTick(ms: number) {
  const [now, set] = useState(Date.now());
  useEffect(() => { const t = window.setInterval(() => set(Date.now()), ms); return () => clearInterval(t); }, [ms]);
  return now;
}
