"""Which other sites may embed files (hotlinking costs bandwidth).

A browser says what a request is for (Sec-Fetch-Dest) and which page asked (Referer). Opening a
link directly is always fine; an embed is allowed only from this CDN or a listed domain.
Scripts and curl send neither header, so only the rate limits and the daily cap apply to them.
"""
import json
import re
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


def blocked(request: Request, link: str) -> Response:
    """The refusal, in whatever form the embedding element can show."""
    dest = request.headers.get("sec-fetch-dest", "")
    camo = "github-camo" in request.headers.get("user-agent", "").lower()
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    try:
        site = (urlsplit(request.headers.get("referer", "")).hostname or "")[:80]
    except ValueError:
        site = ""
    title = "Nothing is here"
    viewer = "This file can't be shown on this website."
    owner = f"Website owner: {site or 'your site'} isn't allowed to embed from this CDN."
    fix = "To fix this, host the file yourself and update the link."
    if dest == "image" or camo:
        # Big and square: unmissable where no size is set, and still readable when squeezed into a small slot.
        rows = [(250, 110, "BLOCKED"), (370, 110, "IMAGE"), (480, 36, "Nothing is here."),
                (590, 30, f"Website owner: {site or 'your site'}"[:44]), (635, 30, "is not allowed to use this CDN."),
                (680, 30, "Remove this link from your site.")]
        lines = "".join(f'<text x="400" y="{y}" font-size="{size}">{escape(text)}</text>' for y, size, text in rows)
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="800" viewBox="0 0 800 800">'
               '<rect width="800" height="800" fill="#b00020"/>'
               '<rect x="20" y="20" width="760" height="760" fill="none" stroke="#fff" stroke-width="16"/>'
               f'<g fill="#fff" font-family="sans-serif" font-weight="bold" text-anchor="middle">{lines}</g></svg>')
        # GitHub's proxy drops anything that isn't a success.
        return Response(svg, 200 if camo else 403, headers=headers, media_type="image/svg+xml")
    if dest == "script":
        # A refused script would fail silently, so send one that only puts a notice where it was included.
        rows = [(title, "font-size:20px"), (f"Website owner: {site or 'your site'} isn't allowed to use this CDN.",
                "font-weight:normal;margin-top:8px"), ("Remove this link from your site:", "font-weight:normal;margin-top:8px"),
                (link, "font:13px monospace;margin-top:4px")]
        js = ("(function(){var s=document.currentScript,d=document.createElement('div');"
              f"{json.dumps(rows)}.forEach(function(r){{var p=document.createElement('div');"
              "p.textContent=r[0];p.style.cssText=r[1];d.appendChild(p)});"
              "d.style.cssText='background:#b00020;color:#fff;font:bold 16px/1.5 sans-serif;padding:16px;"
              "margin:8px 0;border:4px solid #fff;overflow-wrap:anywhere;text-align:center';"
              "if(s&&s.parentNode&&s.parentNode!==document.head)s.parentNode.insertBefore(d,s.nextSibling);"
              "else addEventListener('DOMContentLoaded',function(){document.body.prepend(d)})})();")
        return Response(js, 200, headers=headers, media_type="text/javascript")
    if dest in ("iframe", "frame", "object", "embed"):
        a = 'style="color:#8ab4f8" target="_blank" rel="noopener"'
        page = (f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
                f'<body style="font:14px system-ui;background:#121213;color:#eee;text-align:center;padding:24px 16px">'
                f'<h1 style="font-size:22px">{title}</h1><p>{escape(viewer)}<br>'
                f'<a {a} href="{escape(link)}">Open the file on the CDN</a></p>'
                f'<hr style="border:0;border-top:1px solid #333336"><p style="color:#a9a9b0">{escape(owner)}<br>'
                f'{escape(fix)}</p>')
        return HTMLResponse(page, 403, headers=headers)
    return PlainTextResponse(f"{title}\n{viewer}\nFile: {link}\n\n{owner}\n{fix}\n", 403, headers=headers)


def link_for(base: str, path: str) -> str:
    """The CDN page for a requested file or folder."""
    path = unquote(path).strip("/")
    for prefix, page in (("api/get/", ""), ("api/thumb/", ""), ("api/pack-batch/", "pack/"), ("api/pack/", "")):
        if path.startswith(prefix):
            path = page + path.removeprefix(prefix)
            break
    return f"{base}/{quote(path)}"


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
