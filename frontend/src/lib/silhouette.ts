/** Top-view aircraft outlines drawn from real span and length, in metres. Nose points up. */
interface Shape { span: number; len: number; sweep: number; engines: 0 | 1 | 2 | 4 | 8; kind: "jet" | "rear" | "prop" | "fighter" | "delta" | "heli" | "straight"; name: string }

const T: Record<string, Shape> = {
  A388: { span: 79.8, len: 72.7, sweep: 33, engines: 4, kind: "jet", name: "Airbus A380" },
  B744: { span: 64.4, len: 70.7, sweep: 37, engines: 4, kind: "jet", name: "Boeing 747-400" },
  B748: { span: 68.4, len: 76.3, sweep: 37, engines: 4, kind: "jet", name: "Boeing 747-8" },
  A124: { span: 73.3, len: 69.1, sweep: 32, engines: 4, kind: "jet", name: "Antonov An-124" },
  A343: { span: 60.3, len: 63.7, sweep: 30, engines: 4, kind: "jet", name: "Airbus A340-300" },
  A346: { span: 63.5, len: 75.4, sweep: 31, engines: 4, kind: "jet", name: "Airbus A340-600" },
  C17: { span: 51.7, len: 53, sweep: 25, engines: 4, kind: "jet", name: "C-17 Globemaster" },
  B52: { span: 56.4, len: 48.5, sweep: 35, engines: 8, kind: "jet", name: "B-52 Stratofortress" },
  K35R: { span: 39.9, len: 41.5, sweep: 35, engines: 4, kind: "jet", name: "KC-135 Stratotanker" },
  E3TF: { span: 44.4, len: 46.6, sweep: 35, engines: 4, kind: "jet", name: "E-3 Sentry" },
  B77W: { span: 64.8, len: 73.9, sweep: 31.6, engines: 2, kind: "jet", name: "Boeing 777-300ER" },
  B77L: { span: 64.8, len: 63.7, sweep: 31.6, engines: 2, kind: "jet", name: "Boeing 777-200LR" },
  B789: { span: 60.1, len: 62.8, sweep: 32, engines: 2, kind: "jet", name: "Boeing 787-9" },
  B788: { span: 60.1, len: 56.7, sweep: 32, engines: 2, kind: "jet", name: "Boeing 787-8" },
  B763: { span: 47.6, len: 54.9, sweep: 31.5, engines: 2, kind: "jet", name: "Boeing 767-300" },
  A359: { span: 64.8, len: 66.8, sweep: 32, engines: 2, kind: "jet", name: "Airbus A350-900" },
  A35K: { span: 64.8, len: 73.8, sweep: 32, engines: 2, kind: "jet", name: "Airbus A350-1000" },
  A332: { span: 60.3, len: 58.8, sweep: 30, engines: 2, kind: "jet", name: "Airbus A330-200" },
  A333: { span: 60.3, len: 63.7, sweep: 30, engines: 2, kind: "jet", name: "Airbus A330-300" },
  A21N: { span: 35.8, len: 44.5, sweep: 25, engines: 2, kind: "jet", name: "Airbus A321neo" },
  A321: { span: 35.8, len: 44.5, sweep: 25, engines: 2, kind: "jet", name: "Airbus A321" },
  A20N: { span: 35.8, len: 37.6, sweep: 25, engines: 2, kind: "jet", name: "Airbus A320neo" },
  A320: { span: 35.8, len: 37.6, sweep: 25, engines: 2, kind: "jet", name: "Airbus A320" },
  A319: { span: 35.8, len: 33.8, sweep: 25, engines: 2, kind: "jet", name: "Airbus A319" },
  B738: { span: 35.8, len: 39.5, sweep: 25, engines: 2, kind: "jet", name: "Boeing 737-800" },
  B739: { span: 35.8, len: 42.1, sweep: 25, engines: 2, kind: "jet", name: "Boeing 737-900" },
  B38M: { span: 35.9, len: 39.5, sweep: 25, engines: 2, kind: "jet", name: "Boeing 737 MAX 8" },
  B39M: { span: 35.9, len: 42.2, sweep: 25, engines: 2, kind: "jet", name: "Boeing 737 MAX 9" },
  A310: { span: 43.9, len: 46.7, sweep: 28, engines: 2, kind: "jet", name: "Airbus A310" },
  A306: { span: 44.8, len: 54.1, sweep: 28, engines: 2, kind: "jet", name: "Airbus A300-600" },
  A339: { span: 64, len: 63.7, sweep: 30, engines: 2, kind: "jet", name: "Airbus A330-900" },
  A318: { span: 34.1, len: 31.4, sweep: 25, engines: 2, kind: "jet", name: "Airbus A318" },
  B737: { span: 35.8, len: 33.6, sweep: 25, engines: 2, kind: "jet", name: "Boeing 737-700" },
  B752: { span: 38, len: 47.3, sweep: 25, engines: 2, kind: "jet", name: "Boeing 757-200" },
  B772: { span: 60.9, len: 63.7, sweep: 31.6, engines: 2, kind: "jet", name: "Boeing 777-200" },
  B78X: { span: 60.1, len: 68.3, sweep: 32, engines: 2, kind: "jet", name: "Boeing 787-10" },
  MD11: { span: 51.7, len: 61.2, sweep: 35, engines: 2, kind: "jet", name: "MD-11" },
  BCS3: { span: 35.1, len: 38.7, sweep: 25, engines: 2, kind: "jet", name: "Airbus A220-300" },
  C56X: { span: 17, len: 15.8, sweep: 0, engines: 2, kind: "rear", name: "Citation Excel" },
  C25A: { span: 15.2, len: 14.5, sweep: 0, engines: 2, kind: "rear", name: "Citation CJ2" },
  E55P: { span: 16.2, len: 15.9, sweep: 23, engines: 2, kind: "rear", name: "Phenom 300" },
  FA7X: { span: 26.2, len: 23.4, sweep: 34, engines: 2, kind: "rear", name: "Falcon 7X" },
  E190: { span: 28.7, len: 36.2, sweep: 24, engines: 2, kind: "jet", name: "Embraer 190" },
  E195: { span: 28.7, len: 38.7, sweep: 24, engines: 2, kind: "jet", name: "Embraer 195" },
  GLEX: { span: 28.7, len: 30.3, sweep: 35, engines: 2, kind: "rear", name: "Global Express" },
  GLF6: { span: 30.4, len: 30.4, sweep: 36, engines: 2, kind: "rear", name: "Gulfstream G650" },
  GLF5: { span: 28.5, len: 29.4, sweep: 27, engines: 2, kind: "rear", name: "Gulfstream G550" },
  CL60: { span: 19.6, len: 20.9, sweep: 25, engines: 2, kind: "rear", name: "Challenger 600" },
  C68A: { span: 22, len: 19, sweep: 13, engines: 2, kind: "rear", name: "Citation Latitude" },
  AT76: { span: 27.1, len: 27.2, sweep: 2, engines: 2, kind: "prop", name: "ATR 72-600" },
  DH8D: { span: 28.4, len: 32.8, sweep: 2, engines: 2, kind: "prop", name: "Dash 8 Q400" },
  C130: { span: 40.4, len: 29.8, sweep: 2, engines: 4, kind: "prop", name: "C-130 Hercules" },
  A400: { span: 42.4, len: 45.1, sweep: 15, engines: 4, kind: "prop", name: "Airbus A400M" },
  C172: { span: 11, len: 8.3, sweep: 0, engines: 1, kind: "straight", name: "Cessna 172" },
  F16: { span: 10, len: 15, sweep: 40, engines: 0, kind: "fighter", name: "F-16" },
  F35: { span: 10.7, len: 15.7, sweep: 35, engines: 0, kind: "fighter", name: "F-35" },
  U2: { span: 31.4, len: 19.2, sweep: 4, engines: 0, kind: "straight", name: "U-2" },
  H60: { span: 16.4, len: 19.8, sweep: 0, engines: 0, kind: "heli", name: "Black Hawk" },
  EC35: { span: 10.2, len: 12.2, sweep: 0, engines: 0, kind: "heli", name: "EC135" },
};

const BY_CATEGORY: Record<string, string> = {
  Military: "C17", "Large Airliners": "B77W", Cargo: "B763", "Business Jets": "GLF6", Helicopters: "EC35",
  Government: "B738", Experimental: "U2", "VIP Aircraft": "GLEX", Commercial: "A320", "All Aircraft": "A320",
};

export function shapeFor(type?: string | null, category?: string | null): Shape & { exact: boolean; code: string } {
  const t = (type || "").toUpperCase();
  if (T[t]) return { ...T[t], exact: true, code: t };
  let code = BY_CATEGORY[category || ""] || "A320";
  if (/^(F1[0-9]|F2|F3|SU|MG|EUFI|RFAL)/.test(t)) code = "F16";
  else if (/^(H|EC|AS|AW|A1[0-9]9|R44|R22|B06|S76)/.test(t) && t !== "HAWK") code = "EC35";
  else if (/^(C1[5-8]|C2[01]|P28|SR2|DA4|DV2|BE3)/.test(t) && t !== "C17") code = "C172";
  else if (/^(GL|GA|CL|C5|C6|C7|LJ|FA|F2TH|E5|H25)/.test(t)) code = "GLF6";
  else if (/^(AT|DH|SF|JS)/.test(t)) code = "AT76";
  return { ...T[code], exact: false, code: t };
}
export const typeName = (type?: string | null) => T[(type || "").toUpperCase()]?.name ?? "";

const n = (v: number) => v.toFixed(2);

/** Path centred on 0,0 in metres. */
export function outline(s: Shape): string {
  const L = s.len, H = L / 2, half = s.span / 2;
  if (s.kind === "heli") {
    const w = L * 0.095, r = half;
    const blades = [20, 110, 200, 290].map((d) => {
      const a = (d * Math.PI) / 180, cx = Math.sin(a) * r, cy = -Math.cos(a) * r - H * 0.28;
      const px = Math.cos(a) * 0.32, py = Math.sin(a) * 0.32;
      return `M${n(-px)} ${n(-H * 0.28 - py)}L${n(cx - px)} ${n(cy - py)}L${n(cx + px)} ${n(cy + py)}L${n(px)} ${n(-H * 0.28 + py)}Z`;
    }).join("");
    return `M0 ${n(-H * 0.85)}C${n(w * 1.3)} ${n(-H * 0.8)} ${n(w * 1.4)} ${n(-H * 0.2)} ${n(w)} ${n(H * 0.05)}L${n(w * 0.25)} ${n(H * 0.3)}L${n(w * 0.2)} ${n(H * 0.86)}L${n(w * 1.6)} ${n(H * 0.9)}V${n(H)}H${n(-w * 1.6)}V${n(H * 0.9)}L${n(-w * 0.2)} ${n(H * 0.86)}L${n(-w * 0.25)} ${n(H * 0.3)}L${n(-w)} ${n(H * 0.05)}C${n(-w * 1.4)} ${n(-H * 0.2)} ${n(-w * 1.3)} ${n(-H * 0.8)} 0 ${n(-H * 0.85)}Z${blades}`;
  }
  const small = s.kind === "straight" || s.kind === "fighter";
  const w = s.kind === "fighter" ? L * 0.055 : small ? L * 0.06 : Math.max(L * 0.043, 1.1) * (s.name.includes("A380") || s.name.includes("747") || s.name.includes("124") ? 1.18 : 1);
  const tan = Math.tan((s.sweep * Math.PI) / 180);
  const root = s.kind === "fighter" ? L * 0.42 : small ? L * 0.2 : s.kind === "prop" ? L * 0.13 : L * 0.2;
  const tip = s.kind === "fighter" ? L * 0.07 : small ? L * 0.13 : root * 0.24;
  const le = s.kind === "rear" ? -L * 0.02 : s.kind === "fighter" ? -L * 0.12 : small ? -L * 0.2 : -L * 0.14;
  const run = (half - w) * tan;
  const kink = w + (half - w) * 0.34;
  const teRoot = le + root, teTip = le + run + tip;
  const kinkTe = small || s.kind === "prop" ? teRoot + (teTip - teRoot) * 0.34 : teRoot + (teTip - teRoot) * 0.08;
  const side = (m: 1 | -1) => {
    const x = (v: number) => n(v * m);
    const wing = `L${x(w)} ${n(le)}L${x(half - 0.4)} ${n(le + run)}Q${x(half)} ${n(le + run + tip * 0.3)} ${x(half)} ${n(teTip)}L${x(kink)} ${n(kinkTe)}L${x(w)} ${n(teRoot)}`;
    const ts = s.kind === "fighter" ? half * 0.55 : half * (small ? 0.32 : 0.34);
    const tl = H * (s.kind === "rear" ? 0.8 : 0.74), tr = L * (small ? 0.1 : 0.095);
    const tail = `L${x(w * 0.62)} ${n(tl)}L${x(ts)} ${n(tl + ts * Math.max(tan, 0.15))}V${n(tl + ts * Math.max(tan, 0.15) + tr * 0.42)}L${x(w * 0.35)} ${n(tl + tr * 1.15)}`;
    return { wing, tail };
  };
  const r = side(1), l = side(-1);
  const rev = (seg: string) => seg; // left side drawn as its own closed contour for simplicity
  const body = `M0 ${n(-H)}C${n(w * 0.7)} ${n(-H + w * 0.5)} ${n(w)} ${n(-H + w * 1.9)} ${n(w)} ${n(-H + w * 3.2)}${r.wing}${r.tail}L0 ${n(H)}Z`;
  const bodyL = `M0 ${n(-H)}C${n(-w * 0.7)} ${n(-H + w * 0.5)} ${n(-w)} ${n(-H + w * 1.9)} ${n(-w)} ${n(-H + w * 3.2)}${rev(l.wing)}${rev(l.tail)}L0 ${n(H)}Z`;
  let eng = "";
  // Left-hand parts are drawn mirrored (negative ew), so they wind the same way as the left half and never cut a hole in it.
  const pod = (x: number, y: number, ew: number, el: number) => `M${n(x - ew)} ${n(y)}Q${n(x)} ${n(y - Math.abs(ew) * 0.7)} ${n(x + ew)} ${n(y)}L${n(x + ew * 0.8)} ${n(y + el)}H${n(x - ew * 0.8)}Z`;
  const at = (x: number) => le + (x - w) * tan;
  if (s.kind === "rear") for (const m of [-1, 1]) eng += pod(m * w * 1.95, H * 0.36, m * w * 0.62, L * 0.15);
  else if (s.kind === "prop" || (s.kind === "straight" && s.engines)) {
    const xs = s.engines === 4 ? [0.27, 0.55] : s.engines === 2 ? [0.3] : [];
    for (const f of xs) for (const m of [-1, 1]) {
      const x = f * half, y = at(x) - L * 0.09;
      eng += pod(m * x, y, m * w * 0.42, L * 0.12) + `M${n(m * x - m * L * 0.065)} ${n(y)}h${n(m * L * 0.13)}v0.35h${n(-m * L * 0.13)}Z`;
    }
    if (!xs.length) eng += `M${n(-L * 0.11)} ${n(-H - 0.1)}h${n(L * 0.22)}v0.22h${n(-L * 0.22)}Z`;
  } else if (s.engines) {
    const xs = s.engines === 8 ? [0.33, 0.39, 0.62, 0.68] : s.engines === 4 ? [0.36, 0.64] : [0.33];
    const ew = s.engines === 2 ? half * 0.055 : half * (s.engines === 8 ? 0.026 : 0.04);
    for (const f of xs) for (const m of [-1, 1]) { const x = f * half; eng += pod(m * x, at(x) - L * 0.055, m * ew, L * 0.085); }
  }
  return body + bodyL + eng;
}
