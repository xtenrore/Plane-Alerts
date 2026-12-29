import { useEffect } from "react";
import { Link, useLocation } from "react-router-dom";
import { Brand, Note } from "@/ui/kit";
import { LegalLinks } from "@/ui/LegalLinks";
import privacy from "../../../privacypolicy?raw";
import terms from "../../../termofservice?raw";
import kvkk from "../../../legal/kvkk?raw";
import cookies from "../../../legal/cookies?raw";
import deletion from "../../../legal/data-deletion?raw";
import contact from "../../../legal/contact?raw";

const HOME = "https://planealerts.xtenrore.com";
const PAGES: Record<string, { text: string; lang?: string }> = {
  "/privacy": { text: privacy }, "/terms": { text: terms }, "/kvkk": { text: kvkk, lang: "tr" },
  "/cookies": { text: cookies }, "/data-deletion": { text: deletion }, "/contact": { text: contact },
};

const linked = (t: string) => t.split(/(https?:\/\/[^\s]+[^\s.,;)]|[\w.+-]+@[\w-]+\.[\w.]*\w)/g).map((s, i) => !(i % 2) ? s : s.startsWith(`${HOME}/`) ? <Link key={i} to={s.slice(HOME.length)}>{s.slice(8)}</Link> : <a key={i} href={s.startsWith("http") ? s : `mailto:${s}`} rel="noreferrer">{s.replace(/^https:\/\//, "")}</a>);
/** The texts are plain files, also read on GitHub: numbered headings, lists with a star, and "Name: value" lines. */
function block(b: string, i: number) {
  const lines = b.split("\n").map((l) => l.trim());
  if (/^\d+\.\d+ /.test(b)) return <h3 key={i}>{b}</h3>;
  if (/^\d+\. /.test(b) && lines.length === 1) return <h2 key={i}>{b}</h2>;
  if (lines.every((l) => l.startsWith("* "))) return <ul key={i}>{lines.map((l, n) => <li key={n}>{linked(l.slice(2))}</li>)}</ul>;
  if (lines.length > 1 && lines.every((l) => /^[^:]{2,40}: /.test(l))) return <dl key={i}>{lines.map((l, n) => { const at = l.indexOf(": "); return <div key={n}><dt>{l.slice(0, at)}</dt><dd>{linked(l.slice(at + 2))}</dd></div>; })}</dl>;
  if (lines.length === 1 && b.length < 60 && !/[.:;,?!)]$|https?:|: /.test(b)) return <h3 key={i}>{b}</h3>;
  return <p key={i}>{linked(b)}</p>;
}

export function Legal() {
  const { pathname } = useLocation(), page = PAGES[pathname.replace(/\/$/, "")] ?? PAGES["/privacy"];
  const [title, ...rest] = page.text.trim().split(/\n\s*\n/).map((b) => b.trim()).filter((b) => b && b !== "⸻" && !/^End of /.test(b));
  useEffect(() => { const was = document.title; document.title = `${title.replace(/^Plane Alerts /, "")} | Plane Alerts`; return () => { document.title = was; }; }, [title]);
  return (
    <div className="ld legal">
      <header><Link to="/" className="brand"><Brand /></Link></header>
      <main lang={page.lang ?? "en"}>
        <h1>{title.replace(/^Plane Alerts /, "")}</h1>
        {location.origin !== HOME ? <Note>This text is about {HOME.slice(8)}. Whoever runs this server is responsible for the data on it.</Note> : null}
        {rest.map(block)}
      </main>
      <footer><LegalLinks /></footer>
    </div>
  );
}
