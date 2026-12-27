import { useSyncExternalStore } from "react";

/** Is the server there? Every answer and every failed request of the page is reported here. */
export interface Reach { away: number | null; last: number; next: number; offline: boolean }
const LINE_MS = 10_000, PAGE_MS = 60_000, listeners = new Set<() => void>();
let now: Reach = { away: null, last: Date.now(), next: 0, offline: false }, timer = 0, tries = 0;
const set = (part: Partial<Reach>) => { now = { ...now, ...part }; listeners.forEach((f) => f()); };

export function answered() {
  if (now.away === null) { now.last = Date.now(); return; }
  clearTimeout(timer); tries = 0; set({ away: null, last: Date.now(), next: 0, offline: false });
  window.dispatchEvent(new Event("online")); // whoever waits with a growing pause tries again at once
}
export function unanswered() {
  if (now.away !== null) return;
  set({ away: Date.now() }); plan();
}
function plan() {
  const wait = Math.min(30_000, 3_000 * 1.6 ** tries++) * (1 + Math.random() * 0.3);
  set({ next: Date.now() + wait }); timer = window.setTimeout(() => void look(), wait);
}
/** Any other place on the internet tells whether it is this device that has no connection. */
async function elsewhere(): Promise<boolean> {
  if (navigator.onLine === false) return false;
  try { await fetch("https://www.cloudflare.com/cdn-cgi/trace", { mode: "no-cors", cache: "no-store", credentials: "omit", referrerPolicy: "no-referrer", signal: AbortSignal.timeout(6000) }); return true; } catch { return false; }
}
export async function look() {
  clearTimeout(timer);
  try { const r = await fetch(`${import.meta.env.VITE_API_BASE ?? ""}/api/v7/auth/config`, { credentials: "include", cache: "no-store", signal: AbortSignal.timeout(8000) }); if (r.ok) { answered(); return; } } catch { /* still away */ }
  if (now.away === null) return;
  set({ offline: !(await elsewhere()) }); if (now.away !== null) plan();
}
if (typeof window !== "undefined") window.addEventListener("online", () => { if (now.away !== null) void look(); });
export const useReach = () => useSyncExternalStore((f) => { listeners.add(f); return () => { listeners.delete(f); }; }, () => now);
export const stage = (r: Reach, t: number) => (r.away === null ? "" : t - r.away >= PAGE_MS ? "page" : t - r.away >= LINE_MS ? "line" : "");
