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
BOX = "background:#b00020;color:#fff;font:16px/1.5 sans-serif;padding:16px;border:4px solid #fff;overflow-wrap:anywhere;text-align:center"


def notice(site: str, link: str) -> list[tuple[str, str]]:
    """The one message every blocked file carries, as (kind, text) lines."""
    return [
        ("title", TITLE),
        ("text", "This website tried to use a file from cdn.amit.is-a.dev without permission."),
        ("head", "For visitors"),
        ("text", "Your device is fine. Something just didn't make it onto this page. Want it back? "
                 "Give the site's owner a friendly nudge."),
        ("head", f"For the website owner ({site or 'your site'})"),
        ("text", "This file isn't yours to hotlink. Remove the link below, or host your own copy if you have the "
                 "right to use the file. Want to use this CDN? Email mail@amit.is-a.dev."),
        ("link", link),
    ]


def _svg(lines: list[tuple[str, str]]) -> str:
    y, out = 40, []
    for kind, text in lines:
        size, wrap = {"title": (44, 30), "head": (30, 44), "link": (22, 56)}.get(kind, (26, 50))
        y += 16
        for part in textwrap.wrap(text, wrap):
            y += int(size * 1.35)
            bold = "bold" if kind in ("title", "head") else "normal"
            out.append(f'<text x="400" y="{y}" font-size="{size}" font-weight="{bold}">{escape(part)}</text>')
    height = y + 56
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="800" height="{height}" viewBox="0 0 800 {height}">'
            f'<rect width="800" height="{height}" fill="#b00020"/>'
            f'<rect x="20" y="20" width="760" height="{height - 40}" fill="none" stroke="#fff" stroke-width="12"/>'
            f'<g fill="#fff" font-family="sans-serif" text-anchor="middle">{"".join(out)}</g></svg>')


def blocked(request: Request, link: str) -> Response:
    """The refusal, in whatever form the embedding element can show. Video and audio can show nothing."""
    dest = request.headers.get("sec-fetch-dest", "")
    camo = "github-camo" in request.headers.get("user-agent", "").lower()
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    try:
        site = (urlsplit(request.headers.get("referer", "")).hostname or "")[:80]
    except ValueError:
        site = ""
    lines = notice(site, link)
    plain = "\n\n".join(text for _, text in lines)
    if dest == "image" or camo:
        # GitHub's proxy drops anything that isn't a success.
        return Response(_svg(lines), 200 if camo else 403, headers=headers, media_type="image/svg+xml")
    if dest == "script":
        # Sent as a success, because a refused script or stylesheet would fail silently.
        sizes = {"title": "font-size:22px;font-weight:bold", "head": "font-weight:bold;margin-top:14px",
                 "link": "font:13px monospace;margin-top:10px"}
        rows = [(text, sizes.get(kind, "margin-top:6px")) for kind, text in lines]
        js = ("(function(){var s=document.currentScript,d=document.createElement('div');"
              f"{json.dumps(rows)}.forEach(function(r){{var p=document.createElement('div');"
              "p.textContent=r[0];p.style.cssText=r[1];d.appendChild(p)});"
              f"d.style.cssText={json.dumps(BOX + ';margin:8px 0')};"
              "if(s&&s.parentNode&&s.parentNode!==document.head)s.parentNode.insertBefore(d,s.nextSibling);"
              "else addEventListener('DOMContentLoaded',function(){document.body.prepend(d)})})();")
        return Response(js, 200, headers=headers, media_type="text/javascript")
    if dest == "style":
        content = plain.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\A ")
        css = f'body::before{{content:"{content}";display:block;white-space:pre-wrap;margin:8px;{BOX}}}'
        return Response(css, 200, headers=headers, media_type="text/css")
    if dest in ("iframe", "frame", "object", "embed"):
        body = "".join(
            f'<p><a style="color:#fff" target="_blank" rel="noopener" href="{escape(text)}">{escape(text)}</a></p>'
            if kind == "link" else
            f'<p style="font-weight:{"bold" if kind in ("title", "head") else "normal"}">{escape(text)}</p>'
            for kind, text in lines)
        page = f'<!doctype html><meta charset="utf-8"><title>{TITLE}</title><body style="margin:0;{BOX}">{body}'
        return HTMLResponse(page, 403, headers=headers)
    return PlainTextResponse(plain + "\n", 403, headers=headers)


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
