/** Solar elevation and the sky colours that belong to it. */
export function solarElevation(date: Date, latDeg = 40, lonDeg?: number): number {
  // Without a known longitude, use the clock's own zone as an estimate.
  const lon = lonDeg ?? -date.getTimezoneOffset() / 4;
  const start = Date.UTC(date.getUTCFullYear(), 0, 0);
  const day = (date.getTime() - start) / 86_400_000;
  const g = ((2 * Math.PI) / 365.25) * (day - 81);
  const decl = 0.40928 * Math.sin(g);
  const eot = 9.87 * Math.sin(2 * g) - 7.53 * Math.cos(g) - 1.5 * Math.sin(g);
  const utcMin = date.getUTCHours() * 60 + date.getUTCMinutes() + date.getUTCSeconds() / 60;
  const hourAngle = ((utcMin + eot + 4 * lon) / 4 - 180) * (Math.PI / 180);
  const lat = (latDeg * Math.PI) / 180;
  const s = Math.sin(lat) * Math.sin(decl) + Math.cos(lat) * Math.cos(decl) * Math.cos(hourAngle);
  return (Math.asin(s) * 180) / Math.PI;
}

type RGB = [number, number, number];
interface SkyStop { e: number; top: RGB; low: RGB; sun: RGB; cloud: RGB; light: number }

const STOPS: SkyStop[] = [
  { e: -18, top: [11, 20, 42], low: [48, 72, 104], sun: [150, 172, 210], cloud: [70, 92, 126], light: 0 },
  { e: -8, top: [20, 38, 78], low: [98, 104, 134], sun: [190, 170, 180], cloud: [92, 104, 138], light: 0.08 },
  { e: -2, top: [44, 74, 120], low: [226, 156, 122], sun: [255, 184, 140], cloud: [158, 128, 138], light: 0.3 },
  { e: 5, top: [82, 128, 178], low: [246, 206, 158], sun: [255, 222, 176], cloud: [246, 218, 196], light: 0.7 },
  { e: 16, top: [66, 134, 196], low: [186, 216, 232], sun: [255, 246, 226], cloud: [244, 248, 250], light: 1 },
  { e: 55, top: [38, 110, 184], low: [160, 204, 230], sun: [255, 255, 250], cloud: [255, 255, 255], light: 1 },
];

const mix = (a: RGB, b: RGB, t: number): RGB => [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t];

export interface Sky { top: RGB; low: RGB; sun: RGB; cloud: RGB; light: number; elevation: number }

export function skyFor(elevation: number): Sky {
  const e = Math.max(STOPS[0].e, Math.min(STOPS[STOPS.length - 1].e, elevation));
  let i = 0;
  while (i < STOPS.length - 2 && e > STOPS[i + 1].e) i++;
  const a = STOPS[i], b = STOPS[i + 1];
  const t = (e - a.e) / (b.e - a.e);
  return { top: mix(a.top, b.top, t), low: mix(a.low, b.low, t), sun: mix(a.sun, b.sun, t), cloud: mix(a.cloud, b.cloud, t), light: a.light + (b.light - a.light) * t, elevation };
}

export const css = (c: RGB) => `rgb(${c.map((n) => Math.round(n)).join(" ")})`;

export function skyPhase(elevation: number): string {
  if (elevation < -12) return "night";
  if (elevation < -4) return "twilight";
  if (elevation < 6) return "low sun";
  return "daylight";
}
