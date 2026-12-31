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
    title = "This site isn't allowed to embed this file."
    fix = "Open it on the CDN, or ask the CDN owner to allow your domain:"
    if dest == "image" or camo:
        width = max(440, len(link) * 8 + 32)
        lines = "".join(f'<text x="16" y="{y}">{escape(t)}</text>' for y, t in ((30, title), (54, fix), (78, link)))
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="96" viewBox="0 0 {width} 96">'
               f'<rect width="100%" height="100%" fill="#121213"/><g fill="#eee" font-family="monospace" '
               f'font-size="13">{lines}</g></svg>')
        # GitHub's proxy drops anything that isn't a success.
        return Response(svg, 200 if camo else 403, headers=headers, media_type="image/svg+xml")
    if dest in ("iframe", "frame", "object", "embed"):
        page = (f'<!doctype html><meta charset="utf-8"><body style="font:14px system-ui;background:#121213;color:#eee;padding:16px">'
                f'<b>{escape(title)}</b><p>{escape(fix)}<br><a style="color:#8ab4f8" target="_blank" rel="noopener" '
                f'href="{escape(link)}">{escape(link)}</a></p>')
        return HTMLResponse(page, 403, headers=headers)
    return PlainTextResponse(f"{title}\n{fix}\n{link}\n", 403, headers=headers)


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
