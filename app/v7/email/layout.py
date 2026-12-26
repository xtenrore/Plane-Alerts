"""The one look of every email: white paper, black ink, the Fin. Tables and inline styles, because Gmail reads nothing else.

Everything given to these functions is plain text and is escaped here. Only `Part` is finished HTML.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from html import escape

from app.v7.frontend_routes import configured_address

INK, QUIET, LINE, SUNK = "#0b0d10", "#5d656e", "#d9dde2", "#f1f3f5"
_FONT = "font-family:'Mona Sans','Helvetica Neue',Helvetica,Arial,sans-serif"
# Mail programs that know dark mode take these. Gmail turns the light colours around by itself.
_DARK = (
    ".pa-bg{background:#0b0d10!important}.pa-ink{color:#f4f6f8!important}.pa-quiet{color:#a9b1ba!important}"
    ".pa-line{border-color:#3d444d!important}.pa-sunk{background:#1b1f24!important}"
    ".pa-btn{background:#f4f6f8!important}.pa-btn a{color:#0b0d10!important}"
)


class Part(str):
    """A finished piece of the email."""


def text(words: str, *, quiet: bool = False, size: int = 17) -> Part:
    kind, colour = ("pa-quiet", QUIET) if quiet else ("pa-ink", INK)
    return Part(f'<p class="{kind}" style="margin:0 0 20px;{_FONT};font-size:{size}px;line-height:1.5;color:{colour}">{escape(words)}</p>')


def code(digits: str) -> Part:
    return Part(
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 22px"><tr><td class="pa-sunk pa-ink" align="center" '
        f'style="background:{SUNK};border-radius:8px;padding:24px 8px 24px 18px;{_FONT};font-size:40px;line-height:1;font-weight:700;letter-spacing:10px;color:{INK}">{escape(digits)}</td></tr></table>'
    )


def button(label: str, link: str) -> Part:
    return Part(
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:8px 0 26px"><tr><td class="pa-btn" style="background:{INK};border-radius:8px">'
        f'<a href="{escape(link, quote=True)}" style="display:inline-block;padding:14px 22px;{_FONT};font-size:16px;font-weight:600;color:#ffffff;text-decoration:none">{escape(label)}</a></td></tr></table>'
    )


def rows(items: Iterable[tuple[str, Sequence[str], str, Sequence[str]]]) -> Part:
    """Lines with a name and small print on the left, a value and small print on the right."""
    cell = f"padding:15px 0;border-top:1px solid {LINE};vertical-align:top;{_FONT}"

    def side(big: str, small: Sequence[str]) -> str:
        lines = "".join(f'<br><span class="pa-quiet" style="font-size:14px;line-height:1.45;font-weight:400;color:{QUIET}">{escape(line)}</span>' for line in small if line)
        return f'<span style="font-size:18px;line-height:1.3;font-weight:600">{escape(big)}</span>{lines}'

    body = "".join(
        f'<tr><td class="pa-ink pa-line" style="{cell};color:{INK};padding-right:14px">{side(name, under)}</td>'
        f'<td class="pa-ink pa-line" align="right" style="{cell};color:{INK};white-space:nowrap">{side(value, beside)}</td></tr>'
        for name, under, value, beside in items
    )
    return Part(f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:6px 0 20px;border-collapse:collapse">{body}</table>') if body else Part("")


def letter(title: str, *parts: Part, preview: str = "", why: str = "") -> str:
    """The whole email. `preview` is what the inbox shows next to the subject, `why` says why the person gets it."""
    home = configured_address()
    fin = f'<img src="{escape(home, quote=True)}/icons/icon-192.png?v=fin" width="36" height="36" alt="" style="display:block;border:0;border-radius:8px">' if home else ""
    name = f'<a href="{escape(home, quote=True)}" class="pa-ink" style="color:{INK};text-decoration:none">Plane Alerts</a>' if home else "Plane Alerts"
    brand = (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 0 34px"><tr>'
        + (f'<td style="padding-right:11px">{fin}</td>' if fin else "")
        + f'<td class="pa-ink" style="{_FONT};font-size:18px;font-weight:600;color:{INK}">{name}</td></tr></table>'
    )
    hidden = f'<div style="display:none;max-height:0;overflow:hidden;opacity:0">{escape(preview)}{"&#8199;&#847; " * 60}</div>' if preview else ""
    foot = f'<p class="pa-quiet pa-line" style="margin:14px 0 0;padding:18px 0 0;border-top:1px solid {LINE};{_FONT};font-size:13px;line-height:1.5;color:{QUIET}">{escape(why)}</p>' if why else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
        f"<title>{escape(title)}</title><style>:root{{color-scheme:light dark}}@media (prefers-color-scheme:dark){{{_DARK}}}</style></head>"
        f'<body class="pa-bg" style="margin:0;padding:0;background:#ffffff">{hidden}'
        '<table role="presentation" class="pa-bg" width="100%" cellpadding="0" cellspacing="0" style="background:#ffffff"><tr><td align="center" style="padding:32px 20px 40px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px"><tr><td align="left">'
        f'{brand}<h1 class="pa-ink" style="margin:0 0 18px;{_FONT};font-size:34px;line-height:1.08;letter-spacing:-1px;font-weight:600;color:{INK}">{escape(title)}</h1>'
        f'{"".join(parts)}{foot}</td></tr></table></td></tr></table></body></html>'
    )
