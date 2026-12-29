# The website on Cloudflare, the server at home

Only the official Plane Alerts site works like this. A server that you run yourself serves the website and the API at one address and needs nothing from this page.

| What | Address | Where it comes from |
|---|---|---|
| Website | `https://planealerts.xtenrore.com` | Cloudflare Pages, built from `main` |
| API, sign-in, live line, stations | `https://planealerts-api.xtenrore.com` | the home server, through Cloudflare Tunnel |

## Build

```bash
cd frontend && npm ci && VITE_API_BASE=https://planealerts-api.xtenrore.com SITE_OUT=dist npm run build
```

`VITE_API_BASE` is the address of the server. Without it the site asks the address it came from. With it the build also writes `_redirects`, `_headers`, `robots.txt` and `sitemap.xml`, and puts the address into the service worker.

## Settings of the server

| Name | Value | Why |
|---|---|---|
| `V7_SITE_ORIGINS` | `https://planealerts.xtenrore.com` | The only pages that may use a sign-in. Exact addresses, separated by commas. A star is ignored |
| `V7_PUBLIC_BASE_URL` | `https://planealerts.xtenrore.com` | Links in emails and messages |
| `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` | from Cloudflare Turnstile | Both together switch the captcha on |
| `RECAPTCHA_SITE_KEY`, `RECAPTCHA_SECRET_KEY` | from Google reCAPTCHA, v2 with the checkbox | Optional. Shown only where Turnstile does not load or does not pass |

## Sign-in

- The session cookie belongs to the API's address, is `HttpOnly`, `Secure` and `SameSite=Lax`. Both addresses are below `xtenrore.com`, so the browser sends it along.
- The site cannot read the cookies of the API. It gets the CSRF value with `GET /api/v7/auth/config` and sends it as `X-CSRF-Token`. Pages that are not in `V7_SITE_ORIGINS` get neither the value nor an answer with a sign-in.
- Turnstile's proof is sent as `X-Captcha`. When Cloudflare cannot check it, people still get in; the limits for wrong passwords stay.

## What is kept, and for how long

| Answer | Kept |
|---|---|
| Files in `/assets/` | a year, their names change with every version |
| `sw.js`, the start page | never without asking |
| Everything personal (`/api/v7/`) | never, `no-store` |
| Leaderboard | 30 seconds in the server's memory |
| Public API (`/api/v1/`) | 10 seconds to an hour, as each answer says |

## Live changes

A signed-in page keeps `GET /api/v7/me/live` open. The server only says "look again" there, at most every ten seconds. Without that line the page asks every 30 seconds.

## Old address of the API

`https://planealerts.xtenrore.com/api/...` is answered with a 308 redirect. Programs that follow redirects go on working. Web pages of other people that call the old address from a browser have to change it.

## Back to one address

Point the DNS record `planealerts` to the tunnel again. The server still contains the whole site, so it works as soon as the record is changed. Everybody signs in once more.
