export function km(v?: number | null, digits = 1): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "–";
  return `${v >= 100 ? Math.round(v) : v.toFixed(digits)} km`;
}
export function feet(v?: number | null): string {
  return v === null || v === undefined ? "–" : `${Math.round(v).toLocaleString("en-GB")} ft`;
}
export function int(v?: number | null): string {
  return v === null || v === undefined ? "–" : Math.round(v).toLocaleString("en-GB");
}
export function eta(seconds?: number | null): string {
  if (seconds === null || seconds === undefined) return "–";
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60), r = s % 60;
  return m < 10 && r ? `${m} min ${r} s` : `${Math.round(s / 60)} min`;
}
export function clock(iso?: string | null): string {
  if (!iso) return "–";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "–" : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}
export function stamp(iso?: string | null): string {
  if (!iso) return "–";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "–" : d.toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}
export function ago(iso?: string | null): string {
  if (!iso) return "never";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "–";
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}
export const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
export const errText = (e: unknown, fallback: string) => (e instanceof Error && e.message ? e.message : fallback);
/** Why something is missing, for places that try again by themselves. */
export const passingText = (e: unknown) => `${errText(e, "This could not be loaded.").replace(/\s*Try again in \d+ s\.$/, "")} Trying again by itself.`;
export function icaoTokens(raw: string): string[] {
  return raw.split(/[\s,;]+/).map((s) => s.trim().toUpperCase()).filter((s) => /^[A-Z0-9]{2,4}$/.test(s));
}
