"""Download protection: bot blocking, per-IP rate limits, and a human check (Cloudflare Turnstile) before ZIPs and large files.

The owner's login skips all of it. The human check is on only when TURNSTILE_SITE_KEY and
TURNSTILE_SECRET_KEY are both set; the rate limits always apply. Counters live in memory, so a restart clears them.
"""
import hashlib
import hmac
import os
import re
import time
from collections import deque
from urllib.parse import quote, unquote, urlsplit

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

from . import admin, bandwidth, embeds
from .admin import is_owner
from .storage import get_path_info
from .upload_guard import get_client_ip

RAW_DOMAIN = os.getenv("RAW_DOMAIN", "raw.cdn.amit.is-a.dev")
SITE_KEY = os.getenv("TURNSTILE_SITE_KEY", "")
SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY", "")
FILES_PER_MINUTE = int(os.getenv("DOWNLOADS_PER_MINUTE", "60"))
BYTES_PER_DAY = int(os.getenv("DOWNLOAD_MB_PER_DAY", "200")) * 1024 * 1024
ZIPS_PER_HOUR = int(os.getenv("ZIPS_PER_HOUR", "5"))
PASS_COOKIE = "cdn_human"
PASS_SECONDS = 300
LARGE_FILE_BYTES = int(os.getenv("LARGE_FILE_MB", "5")) * 1024 * 1024
# Services that fetch a file to show it inside their own page or chat.
_PREVIEWERS = re.compile(r"discordbot|github-camo|twitterbot|facebookexternalhit|slackbot|telegrambot|whatsapp", re.I)

# Scrapers and AI crawlers. curl, wget and link-preview bots are deliberately not here.
_BOTS = re.compile(
    r"python-requests|python-httpx|aiohttp|python-urllib|scrapy|go-http-client|libwww-perl|headlesschrome|"
    r"gptbot|claudebot|ccbot|bytespider|amazonbot|perplexitybot|meta-externalagent|"
    r"ahrefsbot|semrushbot|mj12bot|dotbot|petalbot|dataforseobot",
    re.I,
)
_OPEN_PREFIXES = ("/static/", "/assets/", "/favicon.ico", "/ping", "/robots.txt", "/sitemap.xml", "/api/status", "/admin",
                  "/api/admin", "/human")

router = APIRouter()
_files: dict[str, deque] = {}
_bytes: dict[str, deque] = {}
_zips: dict[str, deque] = {}


def _window(table: dict, key: str, seconds: int) -> deque:
    if len(table) > 10000:  # the table can't grow forever
        table.clear()
    dq = table.setdefault(key, deque())
    now = time.time()
    while dq and now - dq[0][0] > seconds:
        dq.popleft()
    return dq


def _too_many(message: str, retry: int) -> PlainTextResponse:
    return PlainTextResponse(message, status_code=429, headers={"Retry-After": str(retry), "Cache-Control": "no-store"})


def _sign(ip: str, expires: str) -> str:
    return hmac.new(SECRET_KEY.encode(), f"{ip}|{expires}".encode(), hashlib.sha256).hexdigest()


def _has_pass(request: Request, ip: str) -> bool:
    for value in (request.cookies.get(PASS_COOKIE, ""), request.query_params.get("pass", "")):
        expires, _, sig = value.partition(".")
        if expires.isdigit() and int(expires) > time.time() and hmac.compare_digest(sig.encode(), _sign(ip, expires).encode()):
            return True
    return False


def _is_embed(request: Request) -> bool:
    """An image, video, script, fetch() and so on: something that could not show a check page."""
    dest = request.headers.get("sec-fetch-dest", "")
    return dest not in ("", "document") or bool(_PREVIEWERS.search(request.headers.get("user-agent", "")))


async def _is_large(path: str) -> bool:
    info = await get_path_info(path.strip("/"))
    return bool(info.get("exists")) and (info.get("size") or 0) > LARGE_FILE_BYTES


def _is_checked_path(path: str) -> bool:
    return _is_zip_path(path) or path.startswith(("/api/get/", "/raw/"))


def _is_zip_path(path: str) -> bool:
    return path.startswith(("/api/pack/", "/api/pack-batch/"))


def _challenge(request: Request, target: str, status: int = 403):
    from .main import CDN_BASE_URL, RAW_BASE_URL, templates  # main imports this module

    path = unquote(target.partition("?")[0]).strip("/")
    label = "Download as .zip"
    if path.startswith(("api/get/", "raw/")):
        file_path = path.removeprefix("api/get/").removeprefix("raw/")
        label, name, back = "Large file", file_path.rsplit("/", 1)[-1], f"/{quote(file_path)}"
    elif path.startswith("api/pack-batch/"):
        batch = path.removeprefix("api/pack-batch/")
        name, back = f"batch-{batch}.zip", f"/pack/{quote(batch)}"
    else:
        folder = path.removeprefix("api/pack").strip("/")
        name = (folder.rsplit("/", 1)[-1] or "everything") + ".zip"
        back = f"/{quote(folder)}"
    response = templates.TemplateResponse(request, "human.html", {
        "page": "human", "label": label, "target": target, "name": name, "back": back, "site_key": SITE_KEY,
        "cdn_base_url": CDN_BASE_URL, "raw_base_url": RAW_BASE_URL,
    }, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/human")
async def human_page(request: Request, next: str = ""):
    if not _is_checked_path(next) or not (SITE_KEY and SECRET_KEY):
        return PlainTextResponse("Bad request", status_code=400)
    return _challenge(request, next, status=200)


@router.post("/human")
async def human(request: Request, next: str = Form(...), token: str = Form("", alias="cf-turnstile-response")):
    if not _is_checked_path(next) or not (SITE_KEY and SECRET_KEY):
        return PlainTextResponse("Bad request", status_code=400)
    ip = get_client_ip(request)
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post("https://challenges.cloudflare.com/turnstile/v0/siteverify",
                             data={"secret": SECRET_KEY, "response": token, "remoteip": ip})
        ok = r.json().get("success") is True
    except (httpx.HTTPError, ValueError):
        ok = False
    if not ok:
        return _challenge(request, next)
    expires = str(int(time.time()) + PASS_SECONDS)
    passed = f"{expires}.{_sign(ip, expires)}"
    target = next
    if next.startswith("/raw/"):  # the raw host can't see this site's cookie, so the pass goes in the link
        from .main import RAW_BASE_URL
        target = RAW_BASE_URL + next.removeprefix("/raw")
        target += ("&" if "?" in target else "?") + f"pass={passed}"
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(PASS_COOKIE, passed, max_age=PASS_SECONDS,
                        httponly=True, secure=True, samesite="lax")
    return response


def _vary(response):
    """A cache must not hand an allowed copy to a site that isn't allowed."""
    response.headers.add_vary_header("Referer, Sec-Fetch-Dest")
    return response


async def protect_downloads(request: Request, call_next):
    path = request.url.path
    if request.method not in ("GET", "HEAD"):
        return await call_next(request)

    raw = request.url.hostname == RAW_DOMAIN
    is_zip = not raw and _is_zip_path(path)
    is_file = raw or is_zip or path.startswith(("/api/get/", "/api/thumb/"))

    # The embed allowlist covers every file, including the raw paths that skip the limits below.
    if is_file and (raw or not is_owner(request)):
        if admin.enabled():
            await admin.ensure_loaded()  # the saved embed settings
        from .main import CDN_BASE_URL, RAW_BASE_URL  # main imports this module
        own_hosts = {RAW_DOMAIN, urlsplit(CDN_BASE_URL).hostname, request.url.hostname}
        if not embeds.allowed(request, own_hosts):
            return embeds.blocked(request, embeds.link_for(CDN_BASE_URL, RAW_BASE_URL, path))

    if path.startswith(_OPEN_PREFIXES) or is_owner(request):
        response = await call_next(request)
        return _vary(response) if is_file else response

    # Raw links are used by scripts and embeds, so they are only rate limited.
    if not raw and _BOTS.search(request.headers.get("user-agent", "")):
        return PlainTextResponse("Automated clients are not allowed here.", status_code=403)
    is_file = is_file or path.startswith("/api/thumb/")
    if not is_file:
        return await call_next(request)
    if path.startswith("/api/thumb/"):  # small, so not counted against the download limits
        return _vary(await call_next(request))

    if bandwidth.over_cap():
        return _too_many("This CDN has used up today's bandwidth. Try again tomorrow (UTC).",
                         bandwidth.seconds_to_reset())

    ip = get_client_ip(request)
    files = _window(_files, ip, 60)
    if len(files) >= FILES_PER_MINUTE:
        return _too_many("Too many downloads. Try again in a minute.", 60)
    used = _window(_bytes, ip, 86400)
    if sum(size for _, size in used) >= BYTES_PER_DAY:
        return _too_many("Daily download limit reached. Try again tomorrow.", 3600)
    zips = _window(_zips, ip, 3600)
    if SITE_KEY and SECRET_KEY and not _has_pass(request, ip):
        if is_zip:
            return _challenge(request, quote(path))
        if raw:
            if not _is_embed(request) and await _is_large(path):
                from .main import CDN_BASE_URL
                query = f"?{request.url.query}" if request.url.query else ""
                target = quote("/raw" + quote(path) + query, safe="")
                return RedirectResponse(f"{CDN_BASE_URL}/human?next={target}", status_code=302,
                                        headers={"Cache-Control": "no-store"})
        elif path.startswith("/api/get/") and not _is_embed(request) and await _is_large(path.removeprefix("/api/get/")):
            return _challenge(request, quote(path))
    if is_zip and len(zips) >= ZIPS_PER_HOUR:
        return _too_many("Too many ZIP downloads. Try again later.", 3600)

    files.append((time.time(), 1))
    response = _vary(await call_next(request))
    if response.status_code in (200, 206):
        if is_zip:
            zips.append((time.time(), 1))
        if request.method == "GET":
            used.append((time.time(), int(response.headers.get("content-length") or 0)))
    return response
