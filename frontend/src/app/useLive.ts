import { useEffect, useRef } from "react";
import { API } from "@/lib/api";

/** An open line on which the server says "look again". Without it, for example behind an old proxy, everything still comes with the usual half-minute question. */
export function useLive(on: boolean, look: () => void) {
  const f = useRef(look); f.current = look;
  useEffect(() => {
    if (!on || typeof EventSource === "undefined") return;
    let line: EventSource | null = null, again = 0, tries = 0;
    const shut = () => { clearTimeout(again); line?.close(); line = null; };
    const open = () => {
      if (line || document.hidden) return;
      line = new EventSource(`${API}/api/v7/me/live`, { withCredentials: true });
      line.onopen = () => { tries = 0; };
      line.addEventListener("look", () => f.current());
      line.addEventListener("over", shut);
      // The browser reconnects by itself after a break, but gives up after an answer like 429 or 503.
      line.onerror = () => { if (line?.readyState === EventSource.CLOSED) { shut(); if (tries++ < 6) again = window.setTimeout(open, 15_000 * 2 ** tries * (1 + Math.random() * 0.3)); } };
    };
    // A page in the background needs no line. On its return the usual question brings it up to date.
    const seen = () => { if (document.hidden) shut(); else { tries = 0; open(); } };
    open(); document.addEventListener("visibilitychange", seen);
    return () => { shut(); document.removeEventListener("visibilitychange", seen); };
  }, [on]);
}
