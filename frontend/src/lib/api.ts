/**
 * Typed same-origin API client with automatic CSRF header injection & HTTP-safe clipboard copy.
 * Never stores passwords or session tokens in localStorage or sessionStorage.
 */

import { answered, unanswered } from "./reach";

/** Where the server is. Empty: at the same address as this page, as on every server that people run themselves. */
export const API: string = (import.meta.env.VITE_API_BASE ?? "").replace(/\/$/, "");
/** The address people see in examples. */
export const API_SHOWN = API || location.origin;
/** At an address of its own the server's cookies cannot be read here, so it tells this value when it is asked who is signed in. */
let csrfTold = "";

export class ApiError extends Error {
  status: number;
  detail: unknown;
  /** How long the server asked to be left alone, in ms. */
  waitMs: number;

  constructor(status: number, message: string, detail?: unknown, waitMs = 0) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.waitMs = waitMs;
  }
}

/** Trouble that ends by itself: no connection (status 0), a full or restarting server. */
export const isPassing = (e: unknown) => e instanceof ApiError && (e.status === 0 || e.status === 408 || e.status === 429 || e.status >= 500);
/** The pause before try number `n`, growing to a minute, and never the same for everybody. */
export function pauseMs(n: number, e?: unknown): number {
  const own = Math.min(60_000, 2_000 * 2 ** Math.min(n, 6)), asked = e instanceof ApiError ? e.waitMs : 0;
  return Math.max(own, asked) * (1 + Math.random() * 0.3);
}
const ANSWER_WITHIN_MS = 30_000;

export function getCookie(name: string): string {
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = document.cookie.match(new RegExp(`(?:^|; )${escaped}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : "";
}

async function request<T>(method: string, url: string, body?: unknown, proof?: string): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (proof) headers["X-Captcha"] = proof;
  const isMutating = method !== "GET" && method !== "HEAD";
  if (isMutating) {
    const csrf = API ? csrfTold : getCookie("pa_v7_csrf");
    if (csrf) {
      headers["X-CSRF-Token"] = csrf;
    }
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
  }

  // Only reading is given up on: a change may still go through, and must not be sent twice.
  const stop = new AbortController(), late = isMutating ? 0 : window.setTimeout(() => stop.abort(), ANSWER_WITHIN_MS);
  let resp: Response, data: unknown;
  try {
    resp = await fetch(API + url, {
      method,
      credentials: "include",
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: stop.signal,
    });
    const contentType = resp.headers.get("content-type") || "";
    data = contentType.includes("application/json") ? await resp.json().catch((e) => { if (e instanceof SyntaxError) return {}; throw e; }) : await resp.text();
  } catch {
    unanswered();
    throw new ApiError(0, stop.signal.aborted ? "The server takes very long to answer." : navigator.onLine === false ? "You are offline." : "The server cannot be reached.");
  } finally {
    clearTimeout(late);
  }

  // Cloudflare answers with 502 to 530 when it does not reach the server. A full server says so itself, in JSON.
  const itself = (resp.headers.get("content-type") || "").includes("application/json");
  if (resp.status >= 502 && !itself) unanswered(); else answered();
  if (!resp.ok) {
    let msg = resp.status >= 500 ? "The server is not answering right now." : `Request failed (HTTP ${resp.status})`;
    if (data && typeof data === "object" && "detail" in data) {
      const det = (data as { detail: unknown }).detail;
      if (typeof det === "string") {
        msg = det;
      } else if (Array.isArray(det) && det.length > 0) {
        const parts = det
          .map((item) => {
            if (typeof item === "string") return item;
            if (item && typeof item === "object") {
              const rec = item as { loc?: unknown[]; msg?: unknown };
              const field = Array.isArray(rec.loc)
                ? rec.loc.filter((seg) => seg !== "body" && seg !== "query").join(".")
                : "";
              const text = rec.msg ? String(rec.msg) : "";
              return field && text ? `${field}: ${text}` : text || field;
            }
            return "";
          })
          .filter(Boolean);
        if (parts.length > 0) {
          msg = parts.slice(0, 3).join("; ");
        }
      } else if (det && typeof det === "object" && "message" in det) {
        msg = String((det as { message: unknown }).message);
      }
    }
    // A sign-in that ended is noticed wherever it shows first. The account answers are left out: they are how it is checked.
    if (resp.status === 401 && !url.startsWith("/api/v7/auth/")) window.dispatchEvent(new Event("pa-signed-out"));
    const wait = Number(resp.headers.get("retry-after"));
    throw new ApiError(resp.status, msg, data && typeof data === "object" ? (data as { detail?: unknown }).detail : data, wait > 0 ? wait * 1000 : 0);
  }
  if (API && url === "/api/v7/auth/config") csrfTold = (data as { csrf_token?: string | null }).csrf_token || "";
  return data as T;
}

export const apiGet = <T>(url: string) => request<T>("GET", url);
export const apiPost = <T>(url: string, body?: unknown, proof?: string) => request<T>("POST", url, body, proof);
export const apiPatch = <T>(url: string, body?: unknown) => request<T>("PATCH", url, body);
export const apiDelete = <T>(url: string) => request<T>("DELETE", url);

/**
 * Copy text reliably on BOTH HTTPS (navigator.clipboard) AND non-HTTPS LAN/Tailscale HTTP origins.
 */
export async function copyToClipboard(text: string): Promise<boolean> {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback
    }
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "true");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    ta.style.top = "0";
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, text.length);
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export function urlBase64ToUint8Array(base64String: string): Uint8Array {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const rawData = window.atob(base64);
  const outputArray = new Uint8Array(rawData.length);
  for (let i = 0; i < rawData.length; ++i) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}
