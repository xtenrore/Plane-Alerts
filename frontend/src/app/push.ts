import { apiGet, apiPost, urlBase64ToUint8Array } from "@/lib/api";
export type Device = "safari_ios" | "chrome_google_ios" | "chrome_android" | "other_android" | "desktop";
export function device(): Device {
  const ua = navigator.userAgent, ios = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  if (ios) return /CriOS|GSA|FxiOS|EdgiOS/.test(ua) ? "chrome_google_ios" : "safari_ios";
  if (/Android/.test(ua)) return /Chrome\//.test(ua) && !/SamsungBrowser|Firefox|OPR|EdgA/.test(ua) ? "chrome_android" : "other_android";
  return "desktop";
}
export const standalone = () => matchMedia("(display-mode: standalone)").matches || (navigator as { standalone?: boolean }).standalone === true;
export const pushReady = () => ({ secure: window.isSecureContext, supported: "serviceWorker" in navigator && "PushManager" in window && "Notification" in window, permission: "Notification" in window ? Notification.permission : "unsupported", standalone: standalone() });
export async function enablePush() {
  const r = pushReady();
  if (!r.secure) throw new Error("Notifications need HTTPS. Open this site through its https address.");
  if (!r.supported) throw new Error(device() === "safari_ios" || device() === "chrome_google_ios" ? "On iPhone and iPad, add Plane Alerts to the Home Screen first and open it from there." : "This browser does not support push notifications.");
  if ((await Notification.requestPermission()) !== "granted") throw new Error("Notifications are blocked for this site. Allow them in the browser settings and try again.");
  await navigator.serviceWorker.register("/sw.js"); const reg = await navigator.serviceWorker.ready;
  const { public_key } = await apiGet<{ public_key: string }>("/api/v7/push/vapid-public-key");
  const key = urlBase64ToUint8Array(public_key);
  let sub = await reg.pushManager.getSubscription();
  // A subscription made with an older server key can never receive anything, so replace it.
  if (sub?.options.applicationServerKey && new Uint8Array(sub.options.applicationServerKey).join() !== key.join()) { await sub.unsubscribe(); sub = null; }
  sub ??= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key as BufferSource });
  const j = sub.toJSON();
  await apiPost("/api/v7/push/subscribe", { endpoint: j.endpoint, keys: j.keys });
}
