const reducedMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

const EASE = "cubic-bezier(.76,0,.18,1)";
let open = false;
/** The pressed button grows into a pair of hangar doors that fill the window, `then` runs behind them, and they slide apart. */
export async function openDoors(from: HTMLElement, then: () => void, word = "API") {
  if (open) return;
  if (reducedMotion() || !from.animate) { then(); return; }
  open = true;
  const r = from.getBoundingClientRect(), W = innerWidth, H = innerHeight, mid = W / 2, cs = getComputedStyle(from);
  const box = document.createElement("div"); box.className = "doors"; box.setAttribute("aria-hidden", "true");
  const dark = cs.backgroundColor === "rgba(0, 0, 0, 0)" ? "#0b0d10" : cs.backgroundColor;
  box.style.setProperty("--d", dark); box.style.setProperty("--w", dark === "rgb(255, 255, 255)" ? "#0b0d10" : "#fff");
  const half = () => { const d = document.createElement("div"), s = document.createElement("span"); s.textContent = word; d.append(s); box.append(d); return { d, s }; };
  const a = half(), b = half(); document.body.append(box);
  const grow = { duration: 620, easing: EASE, fill: "both" as const };
  try {
    const done = box.animate([{ clipPath: `inset(${r.top}px ${W - r.right}px ${H - r.bottom}px ${r.left}px round ${cs.borderTopLeftRadius})` }, { clipPath: "inset(0px 0px 0px 0px round 0px)" }], grow).finished;
    const cx = r.left + r.width / 2 - mid, cy = r.top + r.height / 2 - H / 2;
    for (const x of [a, b]) x.s.animate([{ transform: `translate(${cx}px,${cy}px) scale(.06)`, opacity: 0 }, { opacity: 1, offset: 0.35 }, { transform: "none", opacity: 1 }], grow);
    await done; then(); scrollTo(0, 0);
    await new Promise((ok) => setTimeout(ok, 220));
    box.classList.add("seam");
    const slide = { duration: 900, easing: "cubic-bezier(.7,0,.2,1)", fill: "both" as const };
    a.d.animate([{ transform: "none" }, { transform: "translate3d(-101%,0,0)" }], slide);
    await b.d.animate([{ transform: "none" }, { transform: "translate3d(101%,0,0)" }], slide).finished;
  } finally { box.remove(); open = false; }
}
