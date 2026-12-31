"""Which other sites may embed files (hotlinking costs bandwidth).

A browser says what a request is for (Sec-Fetch-Dest) and which page asked (Referer). Opening a
link directly is always fine; an embed is allowed only from this CDN or a listed domain.
Scripts and curl send neither header, so only the rate limits and the daily cap apply to them.
"""
import json
import re
import textwrap
from html import escape
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel

from . import admin

DEFAULTS = ["amit.is-a.dev", "*.amit.is-a.dev", "github.com"]
_DOMAIN = re.compile(r"^(\*\.)?([a-z0-9-]+\.)+[a-z0-9-]+$|^localhost$")
# Services that fetch a file to show it in their own chat. GitHub's image proxy is handled as github.com.
_PREVIEWERS = re.compile(r"discordbot|twitterbot|facebookexternalhit|slackbot|telegrambot|whatsapp", re.I)

router = APIRouter()


def settings() -> dict:
    return {"on": True, "previews": False, "off": [], "added": [], **admin._state.get("embeds", {})}


def domains() -> list[str]:
    s = settings()
    return [d for d in DEFAULTS if d not in s["off"]] + s["added"]


def _matches(host: str, rule: str) -> bool:
    if rule.startswith("*."):
        return host.endswith(rule[1:])
    return host == rule


def allowed(request: Request, own_hosts: set[str]) -> bool:
    s = settings()
    if not s["on"]:
        return True
    agent = request.headers.get("user-agent", "")
    # GitHub serves README images through its own proxy, which never says which repository asked.
    if "github-camo" in agent.lower():
        return "github.com" in domains()
    if _PREVIEWERS.search(agent):
        return s["previews"]
    dest = request.headers.get("sec-fetch-dest", "")
    if dest == "document":
        return True
    try:
        host = (urlsplit(request.headers.get("referer", "")).hostname or "").lower()
    except ValueError:
        host = ""
    if host:
        return host in own_hosts or any(_matches(host, d) for d in domains())
    # No Referer: a browser embed that hides it is refused; direct requests and non-browsers pass.
    return not dest or request.headers.get("sec-fetch-site", "") in ("same-origin", "none")


TITLE = "Content unavailable"
INTRO = "This website tried to use a file from cdn.amit.is-a.dev without permission."
VISITORS = ("Your device is fine. Something just didn't make it onto this page. Want it back? "
            "Give the site's owner a friendly nudge.")
OWNER = ("This file isn't yours to hotlink. Remove the link below, or host your own copy if you have the "
         "right to use the file. Want to use this CDN? Email mail@amit.is-a.dev.")
SANS, MONO = "system-ui,Segoe UI,Roboto,sans-serif", "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
_LOGO = ('<path d="M29.27 61.11H138.68L89.37 245.11H29.27Z" fill="#f1f1f1"/>'
         '<path d="M166.63 10.89H226.73V194.89H117.32Z" fill="#b7a2fb"/>')


def _plain(site: str, link: str) -> str:
    return "\n\n".join([TITLE, INTRO, "For visitors", VISITORS, f"For the website owner ({site or 'your site'})",
                        OWNER, link]) + "\n"


def _card(site: str, link: str) -> str:
    """The notice as HTML, for frames and scripts. Every style is inline so the host page barely matters."""
    base = f"margin:0;padding:0;letter-spacing:normal;text-transform:none;text-align:left;font-family:{SANS}"
    label = f"{base};font:13px/1.5 {MONO};letter-spacing:3px;color:#b7a2fb;margin-top:22px"
    body = f"{base};font-size:15px;line-height:1.6;color:#d4d4da;margin-top:6px"
    url = escape(link)
    return (
        f'<div style="box-sizing:border-box;max-width:560px;margin:8px auto;padding:20px;background:#0c0c0d;'
        f'border:1px solid #333336;border-top:6px solid #ff6b6b;overflow-wrap:anywhere;text-align:left">'
        f'<div style="display:flex;align-items:center;gap:10px;padding-bottom:14px;border-bottom:1px solid #333336">'
        f'<svg width="28" height="28" viewBox="0 0 256 256" aria-hidden="true">{_LOGO}</svg>'
        f'<span style="flex:1;font:bold 17px {MONO};color:#eee">amit/cdn</span>'
        f'<span style="font:bold 12px {MONO};color:#ff6b6b;background:#2f1919;border:1px solid #6b3030;'
        f'padding:5px 10px;white-space:nowrap">403 BLOCKED</span></div>'
        f'<div style="{base};font-size:26px;font-weight:bold;line-height:1.3;color:#eee;margin-top:18px">{TITLE}</div>'
        f'<div style="{body}">{escape(INTRO)}</div>'
        f'<div style="{label}">FOR VISITORS</div><div style="{body}">{escape(VISITORS)}</div>'
        f'<div style="{label}">FOR THE WEBSITE OWNER</div>'
        f'<div style="{base};font:13px/1.5 {MONO};color:#a9a9b0;margin-top:6px">{escape(site or "your site")}</div>'
        f'<div style="{body}">{escape(OWNER)}</div>'
        f'<a href="{url}" target="_blank" rel="noopener" style="display:block;margin-top:20px;padding:12px 14px;'
        f'background:#121213;border:1px solid #333336;border-left:4px solid #b7a2fb;color:#b7a2fb;'
        f'font:13px/1.5 {MONO};text-decoration:none">{url}</a></div>')


def _svg(site: str, link: str) -> str:
    """The same card as a picture."""
    out, y = [], 122

    def line(x, at, text, size, fill, font=SANS, extra=""):
        out.append(f'<text x="{x}" y="{at}" font-family="{font}" font-size="{size}" fill="{fill}" {extra}>'
                   f'{escape(text)}</text>')

    def block(text, wrap, size, fill, step, font=SANS, extra=""):
        nonlocal y
        for part in textwrap.wrap(text, wrap):
            y += step
            line(48, y, part, size, fill, font, extra)

    def label(text):
        nonlocal y
        y += 64
        line(48, y, text, 19, "#b7a2fb", MONO, 'letter-spacing="3"')

    block(TITLE, 30, 46, "#eee", 66, extra='font-weight="bold"')
    y += 12
    block(INTRO, 50, 25, "#d4d4da", 36)
    label("FOR VISITORS")
    y += 8
    block(VISITORS, 52, 25, "#d4d4da", 36)
    label("FOR THE WEBSITE OWNER")
    block((site or "your site")[:48], 52, 22, "#a9a9b0", 36, MONO)
    y += 6
    block(OWNER, 52, 25, "#d4d4da", 36)
    urls = textwrap.wrap(link, 58)
    top, box = y + 36, 34 + 28 * len(urls)
    out.append(f'<rect x="48" y="{top}" width="704" height="{box}" fill="#121213" stroke="#333336" stroke-width="2"/>'
               f'<rect x="48" y="{top}" width="6" height="{box}" fill="#b7a2fb"/>')
    for i, part in enumerate(urls):
        line(72, top + 40 + 28 * i, part, 19, "#b7a2fb", MONO)
    height = top + box + 48
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="800" height="{height}" viewBox="0 0 800 {height}">'
            f'<rect width="800" height="{height}" fill="#0c0c0d"/>'
            f'<rect x="1" y="1" width="798" height="{height - 2}" fill="none" stroke="#333336" stroke-width="2"/>'
            f'<rect width="800" height="10" fill="#ff6b6b"/>'
            f'<g transform="translate(48 46) scale(0.2)">{_LOGO}</g>'
            f'<text x="116" y="80" font-family="{MONO}" font-size="28" font-weight="bold" fill="#eee">amit/cdn</text>'
            f'<rect x="582" y="52" width="170" height="40" fill="#2f1919" stroke="#6b3030"/>'
            f'<text x="667" y="78" font-family="{MONO}" font-size="17" font-weight="bold" fill="#ff6b6b" '
            f'text-anchor="middle">403 BLOCKED</text>'
            f'<path d="M48 122H752" stroke="#333336" stroke-width="2"/>{"".join(out)}</svg>')


def blocked(request: Request, link: str) -> Response:
    """The refusal, in whatever form the embedding element can show. Video and audio can show nothing."""
    dest = request.headers.get("sec-fetch-dest", "")
    camo = "github-camo" in request.headers.get("user-agent", "").lower()
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    try:
        site = (urlsplit(request.headers.get("referer", "")).hostname or "")[:80]
    except ValueError:
        site = ""
    if camo:
        site = "github.com"  # its proxy sends no Referer, but only GitHub uses it
    if dest == "image" or camo:
        # GitHub's proxy drops anything that isn't a success.
        return Response(_svg(site, link), 200 if camo else 403, headers=headers, media_type="image/svg+xml")
    if dest == "script":
        # Sent as a success, because a refused script or stylesheet would fail silently.
        js = ("(function(){var s=document.currentScript,d=document.createElement('div');"
              f"d.innerHTML={json.dumps(_card(site, link))};"
              "if(s&&s.parentNode&&s.parentNode!==document.head)s.parentNode.insertBefore(d,s.nextSibling);"
              "else addEventListener('DOMContentLoaded',function(){document.body.prepend(d)})})();")
        return Response(js, 200, headers=headers, media_type="text/javascript")
    if dest == "style":
        content = _plain(site, link).strip().replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\A ")
        css = (f'body::before{{content:"{content}";display:block;white-space:pre-wrap;overflow-wrap:anywhere;margin:8px;'
               f'padding:20px;background:#0c0c0d;color:#eee;border:1px solid #333336;border-top:6px solid #ff6b6b;'
               f'font:15px/1.6 {SANS};text-align:left}}')
        return Response(css, 200, headers=headers, media_type="text/css")
    if dest in ("iframe", "frame", "object", "embed"):
        page = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                f'<title>{TITLE}</title><body style="margin:0;padding:8px;background:#0c0c0d">{_card(site, link)}')
        return HTMLResponse(page, 403, headers=headers)
    return PlainTextResponse(_plain(site, link), 403, headers=headers)


def link_for(base: str, raw_base: str, path: str) -> str:
    """The raw address of a requested file (that is what gets embedded); the CDN page for folders and batches."""
    path = unquote(path).strip("/")
    if path.startswith("api/pack-batch/"):
        return f"{base}/pack/{quote(path.removeprefix('api/pack-batch/'))}"
    if path == "api/pack" or path.startswith("api/pack/"):
        return f"{base}/{quote(path.removeprefix('api/pack').strip('/'))}"
    return f"{raw_base}/{quote(path.removeprefix('api/get/').removeprefix('api/thumb/'))}"


class EmbedBody(BaseModel):
    on: bool
    previews: bool
    off: list[str] = []
    added: list[str] = []


def _domain(value: str) -> str:
    value = value.strip().lower()
    if "//" in value:
        value = urlsplit(value).netloc
    value = value.split("/")[0].split(":")[0]
    if not _DOMAIN.match(value) or len(value) > 253:
        raise HTTPException(status_code=400, detail=f"Not a domain: {value[:60]}")
    return value


@router.get("/api/admin/embeds")
async def get_embeds(request: Request):
    admin._require_admin(request)
    await admin.ensure_loaded()
    return {**settings(), "defaults": DEFAULTS}


@router.post("/api/admin/embeds")
async def set_embeds(request: Request, body: EmbedBody):
    admin._require_admin(request)
    if not await admin.ensure_loaded():
        raise HTTPException(status_code=503, detail=admin._load_error)
    added = list(dict.fromkeys(_domain(d) for d in body.added))[:100]
    admin._state["embeds"] = {"on": body.on, "previews": body.previews,
                              "off": [d for d in DEFAULTS if d in body.off],
                              "added": [d for d in added if d not in DEFAULTS]}
    return await admin._mutate_and_save()
