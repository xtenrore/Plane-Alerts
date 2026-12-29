import { Link } from "react-router-dom";

const LINKS = [["/privacy", "Privacy"], ["/terms", "Terms"], ["/cookies", "Cookies"], ["/kvkk", "KVKK"], ["/data-deletion", "Delete your data"], ["/contact", "Contact"]];
export function LegalLinks() { return <nav className="legal-links" aria-label="Legal">{LINKS.map(([to, name]) => <Link key={to} to={to}>{name}</Link>)}</nav>; }
