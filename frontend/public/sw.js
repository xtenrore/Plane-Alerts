/* Plane Alerts v8.6 Service Worker — Native iOS PWA, Android & Desktop Web Push */
"use strict";

const CACHE_NAME = "plane-alerts-v7-shell-v5";
/* The server sends the plain paths. The suffix makes devices fetch the current artwork. */
const art = (p) => (/^\/icons\/[\w-]+\.png$/.test(p) ? `${p}?v=fin` : p);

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

  const options = {
    body: payload.body,
    icon: art(payload.icon || "/icons/icon-192.png"),
    badge: art(payload.badge || "/icons/badge-72.png"),
    tag: payload.tag || "pa-alert",
    renotify: payload.renotify === true,
    timestamp: typeof payload.timestamp_ms === "number" ? payload.timestamp_ms : Date.now(),
    data: payload.data || { url: payload.url || "/app" },
    actions: Array.isArray(payload.actions) ? payload.actions.slice(0, 2) : [],
  };

  const ackPromise =
    options.data && options.data.delivery_id && options.data.ack_token
      ? fetch("/api/v7/push/ack", {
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
  if (event.action === "not_helpful" && data.icao_hex) {
    targetUrl = `/app?feedback=not_helpful&icao=${encodeURIComponent(data.icao_hex)}`;
  } else if (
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
    if (data.eta_seconds !== undefined && data.eta_seconds !== null) qp.set("eta", String(Math.round(Number(data.eta_seconds))));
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
