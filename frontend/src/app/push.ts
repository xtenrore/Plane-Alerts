import { ApiError, apiDelete, apiGet, apiPost, urlBase64ToUint8Array } from "@/lib/api";
import type { PushSub } from "./types";
export type Device = "safari_ios" | "chrome_google_ios" | "chrome_android" | "other_android" | "desktop";
export function device(): Device {
  const ua = navigator.userAgent, ios = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  if (ios) return /CriOS|GSA|FxiOS|EdgiOS/.test(ua) ? "chrome_google_ios" : "safari_ios";
  if (/Android/.test(ua)) return /Chrome\//.test(ua) && !/SamsungBrowser|Firefox|OPR|EdgA/.test(ua) ? "chrome_android" : "other_android";
  return "desktop";
}
export const standalone = () => matchMedia("(display-mode: standalone)").matches || (navigator as { standalone?: boolean }).standalone === true;
export const pushReady = () => ({ secure: window.isSecureContext, supported: "serviceWorker" in navigator && "PushManager" in window && "Notification" in window, permission: "Notification" in window ? Notification.permission : "unsupported", standalone: standalone() });
/** Which entry of "Your devices" is this browser. */
const OWN = "pa-push";
const own = { get: () => { try { return localStorage.getItem(OWN) || ""; } catch { return ""; } }, set: (id: string) => { try { localStorage.setItem(OWN, id); } catch { /* storage blocked */ } } };
const serverKey = async () => urlBase64ToUint8Array((await apiGet<{ public_key: string }>("/api/v7/push/vapid-public-key")).public_key);
const madeFor = (sub: PushSubscription, key: Uint8Array) => !sub.options.applicationServerKey || new Uint8Array(sub.options.applicationServerKey).join() === key.join();
const refused = (s: PushSub) => /^HTTP 40[13]/.test(s.last_error || "");

async function connect(reg: ServiceWorkerRegistration, key: Uint8Array, fresh = false): Promise<void> {
  let sub = await reg.pushManager.getSubscription();
  // A subscription made with an older server key can never receive anything, so replace it.
  if (sub && (fresh || !madeFor(sub, key))) { await sub.unsubscribe(); sub = null; }
  sub ??= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key as BufferSource });
  const j = sub.toJSON();
  try { const r = await apiPost<{ subscription?: PushSub }>("/api/v7/push/subscribe", { endpoint: j.endpoint, keys: j.keys }); if (r.subscription) own.set(r.subscription.id); }
  catch (e) { if (fresh || !(e instanceof ApiError && e.status === 409)) throw e; await connect(reg, key, true); }
}

/** Renews this browser's subscription when it can no longer receive anything: the server has new keys, or the browser
 *  dropped it. A device the person removed or never turned on stays off. */
export async function keepPush(): Promise<boolean> {
  const r = pushReady();
  if (!r.secure || !r.supported || r.permission !== "granted") return false;
  const reg = await navigator.serviceWorker.getRegistration(); if (!reg) return false;
  const { subscriptions } = await apiGet<{ subscriptions: PushSub[] }>("/api/v7/push/subscriptions");
  const mine = subscriptions.find((s) => s.id === own.get()), sub = await reg.pushManager.getSubscription();
  if (!mine && (own.get() || !sub || !subscriptions.length)) return false;
  const key = await serverKey();
  if (mine ? sub && mine.is_active && !refused(mine) && madeFor(sub, key) : madeFor(sub!, key) && !subscriptions.some(refused)) return false;
  await connect(reg, key, true);
  if (mine) await apiDelete(`/api/v7/push/subscriptions/${mine.id}`).catch(() => { /* it stays in the list as stopped */ });
  return true;
}
export async function enablePush() {
  const r = pushReady();
  if (!r.secure) throw new Error("Notifications need HTTPS. Open this site through its https address.");
  if (!r.supported) throw new Error(device() === "safari_ios" || device() === "chrome_google_ios" ? "On iPhone and iPad, add Plane Alerts to the Home Screen first and open it from there." : "This browser does not support push notifications.");
  if ((await Notification.requestPermission()) !== "granted") throw new Error("Notifications are blocked for this site. Allow them in the browser settings and try again.");
  await navigator.serviceWorker.register("/sw.js"); const reg = await navigator.serviceWorker.ready;
  await connect(reg, await serverKey());
}
