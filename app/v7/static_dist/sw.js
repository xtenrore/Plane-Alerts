/* Plane Alerts service worker: web push on iOS, Android and desktop */
"use strict";

/* Filled in when the site is built for an address of its own, see vite.config.ts. */
const API = "";

const CACHE_NAME = "plane-alerts-v7-shell-v5";
/* The server sends the plain paths. The suffix makes devices fetch the current artwork. */
const art = (p) => (/^\/icons\/[\w-]+\.png$/.test(p) ? `${p}?v=fin` : p);

const LATE_S = 30;
/* A phone that was asleep gets the message late. The time until the pass is then worked out again from the time of the pass. */
function rightNow(body, data, sentMs) {
  const at = Number(data && data.passes_at), late = (Date.now() - sentMs) / 1000;
  if (!at || !(late > LATE_S)) return body;
  const left = Math.round(at - Date.now() / 1000);
  const said = left <= 0 ? "Has passed" : `ETA ${[Math.floor(left / 60), left % 60].map((n) => String(n).padStart(2, "0")).join(":")}`;
  return String(body).replace(/\bETA [^·\n]*[^·\n\s]/, said);
}

self.addEventListener("install", (event) => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(["/", "/manifest.webmanifest"]).catch(() => {}))
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    Promise.all([
      self.clients.claim(),
      caches.keys().then((keys) =>
        Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
      ),
    ])
  );
});

self.addEventListener("push", (event) => {
  let payload = {
    title: "Plane Alerts",
    body: "Aircraft approaching overhead.",
    url: "/app",
    tag: "pa-alert",
    icon: "/icons/icon-192.png",
    badge: "/icons/badge-72.png",
    actions: [{ action: "view", title: "View Flight" }],
    data: { url: "/app" },
  };
  if (event.data) {
    try {
      const parsed = event.data.json();
      payload = { ...payload, ...parsed, data: { url: parsed.url || "/app", ...(parsed.data || {}) } };
    } catch {
      payload.body = event.data.text();
    }
  }

  const sentMs = typeof payload.timestamp_ms === "number" ? payload.timestamp_ms : Date.now();
  const options = {
    body: rightNow(payload.body, payload.data, sentMs),
    icon: art(payload.icon || "/icons/icon-192.png"),
    badge: art(payload.badge || "/icons/badge-72.png"),
    tag: payload.tag || "pa-alert",
    renotify: payload.renotify === true,
    timestamp: sentMs,
    data: payload.data || { url: payload.url || "/app" },
    actions: Array.isArray(payload.actions) ? payload.actions.slice(0, 2) : [],
  };

  const ackPromise =
    options.data && options.data.delivery_id && options.data.ack_token
      ? fetch(API + "/api/v7/push/ack", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            delivery_id: String(options.data.delivery_id),
            ack_token: String(options.data.ack_token),
          }),
          keepalive: true,
        }).catch(() => undefined)
      : Promise.resolve();

  event.waitUntil(
    Promise.all([
      self.registration.showNotification(payload.title || "Plane Alerts", options),
      ackPromise,
    ])
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  let targetUrl = data.url || "/app";
  if (
    !targetUrl.includes("plane=1") &&
    (data.pass_id || data.icao_hex || data.callsign)
  ) {
    const qp = new URLSearchParams({ plane: "1" });
    if (data.pass_id) qp.set("pass_id", String(data.pass_id));
    if (data.icao_hex) qp.set("icao", String(data.icao_hex));
    if (data.callsign) qp.set("callsign", String(data.callsign));
    if (data.aircraft_type) qp.set("type", String(data.aircraft_type));
    if (data.registration) qp.set("reg", String(data.registration));
    if (data.cpa_km !== undefined && data.cpa_km !== null) qp.set("cpa", String(data.cpa_km));
    if (data.altitude_ft !== undefined && data.altitude_ft !== null) qp.set("alt", String(data.altitude_ft));
    if (data.ground_speed_kt !== undefined && data.ground_speed_kt !== null) qp.set("gs", String(data.ground_speed_kt));
    if (data.passes_at) qp.set("at", String(data.passes_at));
    targetUrl = `/app?${qp.toString()}`;
  }

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if ("focus" in client && client.url.startsWith(self.location.origin)) {
          try {
            client.postMessage({ type: "OPEN_PLANE_INFO", url: targetUrl, data });
          } catch {
            // ignore postMessage errors
          }
          if ("navigate" in client) {
            return client
              .navigate(targetUrl)
              .catch(() => undefined)
              .then(() => client.focus());
          }
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});
