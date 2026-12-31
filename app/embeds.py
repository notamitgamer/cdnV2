"""Which other sites may embed files (hotlinking costs bandwidth).

A browser says what a request is for (Sec-Fetch-Dest) and which page asked (Referer). Opening a
link directly is always fine; an embed is allowed only from this CDN or a listed domain.
Scripts and curl send neither header, so only the rate limits and the daily cap apply to them.
"""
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
    base = "{0.scheme}://{0.netloc}".format(urlsplit(link))
    dash = f"{base}/admin/embeds"
    title = "Nothing is here"
    viewer = "This file can't be shown on this website."
    owner = f"CDN owner: to fix this, allow {site or 'the site'} in the dashboard:"
    if dest == "image" or camo:
        rows = [(34, 20, "#eee", title), (60, 13, "#eee", viewer), (82, 13, "#eee", f"File: {link}"),
                (116, 12, "#a9a9b0", owner), (134, 12, "#a9a9b0", dash)]
        width = max(460, max(len(text) for *_, text in rows) * 8 + 32)
        lines = "".join(f'<text x="16" y="{y}" font-size="{size}" fill="{fill}">{escape(text)}</text>'
                        for y, size, fill, text in rows)
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="150" viewBox="0 0 {width} 150">'
               f'<rect width="100%" height="100%" fill="#121213"/><path d="M16 96H{width - 16}" stroke="#333336"/>'
               f'<g font-family="monospace">{lines}</g></svg>')
        # GitHub's proxy drops anything that isn't a success.
        return Response(svg, 200 if camo else 403, headers=headers, media_type="image/svg+xml")
    if dest in ("iframe", "frame", "object", "embed"):
        a = 'style="color:#8ab4f8" target="_blank" rel="noopener"'
        page = (f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
                f'<body style="font:14px system-ui;background:#121213;color:#eee;text-align:center;padding:24px 16px">'
                f'<h1 style="font-size:22px">{title}</h1><p>{escape(viewer)}<br>'
                f'<a {a} href="{escape(link)}">Open the file on the CDN</a></p>'
                f'<hr style="border:0;border-top:1px solid #333336"><p style="color:#a9a9b0">{escape(owner)}<br>'
                f'<a {a} href="{escape(dash)}">{escape(dash)}</a></p>')
        return HTMLResponse(page, 403, headers=headers)
    return PlainTextResponse(f"{title}\n{viewer}\nFile: {link}\n\n{owner}\n{dash}\n", 403, headers=headers)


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
