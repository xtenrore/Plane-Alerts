import { useSyncExternalStore } from "react";

/** Chrome and its relatives offer to install the app once, early and only when asked at the right moment. Keep the offer. */
interface Offer extends Event { prompt: () => Promise<void>; userChoice: Promise<{ outcome: "accepted" | "dismissed" }> }
let offer: Offer | null = null, done = false;
const listeners = new Set<() => void>(), tell = () => listeners.forEach((f) => f());
export function watchInstall() {
  addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); offer = e as Offer; tell(); });
  addEventListener("appinstalled", () => { offer = null; done = true; tell(); });
}
const now = () => (done ? "done" : offer ? "ready" : "none");
export const useInstall = () => useSyncExternalStore((f) => { listeners.add(f); return () => { listeners.delete(f); }; }, now);
/** The browser takes each offer only once. */
export async function install(): Promise<boolean> {
  const o = offer; if (!o) return false;
  offer = null; await o.prompt(); const yes = (await o.userChoice).outcome === "accepted"; tell(); return yes;
}
