import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

const api = (process.env.VITE_API_BASE ?? "").replace(/\/$/, ""), site = "https://planealerts.xtenrore.com";
const outDir = process.env.SITE_OUT || "../app/v7/static_dist";

/** For Cloudflare Pages: the server is somewhere else, so what it did beside its answers has to be files. */
function apart(): Plugin {
  return {
    name: "site-apart-from-the-server",
    closeBundle() {
      if (!api) return;
      if (!/^https?:\/\/[a-z0-9.-]+(:\d+)?$/.test(api)) throw new Error("VITE_API_BASE has to look like https://api.example.com");
      const file = (name: string) => path.resolve(__dirname, outDir, name), sw = readFileSync(file("sw.js"), "utf8");
      if (!sw.includes('const API = "";')) throw new Error("sw.js has no place for the address of the server");
      writeFileSync(file("sw.js"), sw.replace('const API = "";', `const API = ${JSON.stringify(api)};`));
      // Old links and programs still work. 308 keeps the method.
      writeFileSync(file("_redirects"), [`/api/* ${api}/api/:splat 308`, `/next60-ui ${api}/next60-ui 302`, `/admin /admin-v7 302`, "/icon /icons/icon-512.png 200", "/favicon.ico /icons/icon-192.png 200", `/health ${api}/health 302`, `/ready ${api}/ready 302`].join("\n") + "\n");
      const common = ["X-Content-Type-Options: nosniff", "Referrer-Policy: strict-origin-when-cross-origin", "X-Frame-Options: DENY", "Content-Security-Policy: object-src 'none'; base-uri 'self'; frame-ancestors 'none'"];
      writeFileSync(file("_headers"), [["/*", ...common], ["/assets/*", "Cache-Control: public, max-age=31536000, immutable"], ["/sw.js", "Cache-Control: no-cache"], ["/manifest.webmanifest", "Cache-Control: no-cache"]].map(([at, ...rules]) => [at, ...rules.map((r) => `  ${r}`)].join("\n")).join("\n") + "\n");
      writeFileSync(file("robots.txt"), `User-agent: *\nAllow: /\nDisallow: /app\nDisallow: /admin-v7\nDisallow: /settings\nDisallow: /summaries\nSitemap: ${site}/sitemap.xml\n`);
      writeFileSync(file("sitemap.xml"), `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n${["/", "/developers", "/auth", "/privacy", "/terms", "/kvkk", "/cookies", "/data-deletion", "/contact"].map((p) => `  <url><loc>${site}${p}</loc></url>\n`).join("")}</urlset>\n`);
    },
  };
}

export default defineConfig({
  plugins: [react(), apart()],
  resolve: { alias: { "@": path.resolve(__dirname, "./src") } },
  server: {
    port: 5188,
    proxy: {
      "/api": { target: "http://127.0.0.1:8000", ws: true },
      "/health": "http://127.0.0.1:8000",
    },
  },
  build: { outDir, emptyOutDir: true, sourcemap: false, chunkSizeWarningLimit: 700 },
});
