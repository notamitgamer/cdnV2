"""Download protection: bot blocking, per-IP rate limits, and a human check (Cloudflare Turnstile) before ZIPs.

The owner's login skips all of it. The human check is on only when TURNSTILE_SITE_KEY and
TURNSTILE_SECRET_KEY are both set; the rate limits always apply. Counters live in memory, so a restart clears them.
"""
import hashlib
import hmac
import html
import os
import re
import time
from collections import deque
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from .admin import is_owner
from .upload_guard import get_client_ip

RAW_DOMAIN = os.getenv("RAW_DOMAIN", "raw.cdn.amit.is-a.dev")
SITE_KEY = os.getenv("TURNSTILE_SITE_KEY", "")
SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY", "")
FILES_PER_MINUTE = int(os.getenv("DOWNLOADS_PER_MINUTE", "60"))
BYTES_PER_DAY = int(os.getenv("DOWNLOAD_MB_PER_DAY", "200")) * 1024 * 1024
ZIPS_PER_HOUR = int(os.getenv("ZIPS_PER_HOUR", "5"))
PASS_COOKIE = "cdn_human"
PASS_SECONDS = 3600

# Scrapers and AI crawlers. curl, wget and link-preview bots are deliberately not here.
_BOTS = re.compile(
    r"python-requests|python-httpx|aiohttp|python-urllib|scrapy|go-http-client|libwww-perl|headlesschrome|"
    r"gptbot|claudebot|ccbot|bytespider|amazonbot|perplexitybot|meta-externalagent|"
    r"ahrefsbot|semrushbot|mj12bot|dotbot|petalbot|dataforseobot",
    re.I,
)
_OPEN_PREFIXES = ("/static/", "/assets/", "/favicon.ico", "/ping", "/robots.txt", "/api/status", "/admin",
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
    expires, _, sig = request.cookies.get(PASS_COOKIE, "").partition(".")
    return expires.isdigit() and int(expires) > time.time() and hmac.compare_digest(sig, _sign(ip, expires))


def _is_zip_path(path: str) -> bool:
    return path.startswith(("/api/pack/", "/api/pack-batch/"))


def _challenge(target: str, status: int = 403) -> HTMLResponse:
    page = f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Quick check</title>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>
<body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#121213;color:#eee;font:15px system-ui">
<form method="post" action="/human" style="text-align:center">
<p>Confirm you're human to download this ZIP.</p>
<input type="hidden" name="next" value="{html.escape(target)}">
<div class="cf-turnstile" data-theme="dark" data-sitekey="{html.escape(SITE_KEY)}" data-callback="done"></div>
</form><script>function done(){{document.forms[0].submit()}}</script>"""
    return HTMLResponse(page, status_code=status, headers={"Cache-Control": "no-store"})


@router.post("/human")
async def human(request: Request, next: str = Form(...), token: str = Form("", alias="cf-turnstile-response")):
    if not _is_zip_path(next) or not (SITE_KEY and SECRET_KEY):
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
        return _challenge(next)
    expires = str(int(time.time()) + PASS_SECONDS)
    response = RedirectResponse(next, status_code=303)
    response.set_cookie(PASS_COOKIE, f"{expires}.{_sign(ip, expires)}", max_age=PASS_SECONDS,
                        httponly=True, secure=True, samesite="lax")
    return response


async def protect_downloads(request: Request, call_next):
    path = request.url.path
    if request.method not in ("GET", "HEAD") or path.startswith(_OPEN_PREFIXES) or is_owner(request):
        return await call_next(request)

    raw = request.url.hostname == RAW_DOMAIN
    is_zip = not raw and _is_zip_path(path)
    is_file = raw or is_zip or path.startswith("/api/get/")

    # Raw links are used by scripts and embeds, so they are only rate limited.
    if not raw and _BOTS.search(request.headers.get("user-agent", "")):
        return PlainTextResponse("Automated clients are not allowed here.", status_code=403)
    if not is_file:
        return await call_next(request)

    ip = get_client_ip(request)
    files = _window(_files, ip, 60)
    if len(files) >= FILES_PER_MINUTE:
        return _too_many("Too many downloads. Try again in a minute.", 60)
    used = _window(_bytes, ip, 86400)
    if sum(size for _, size in used) >= BYTES_PER_DAY:
        return _too_many("Daily download limit reached. Try again tomorrow.", 3600)
    zips = _window(_zips, ip, 3600)
    if is_zip:
        if SITE_KEY and SECRET_KEY and not _has_pass(request, ip):
            return _challenge(quote(path))
        if len(zips) >= ZIPS_PER_HOUR:
            return _too_many("Too many ZIP downloads. Try again later.", 3600)

    files.append((time.time(), 1))
    response = await call_next(request)
    if response.status_code in (200, 206):
        if is_zip:
            zips.append((time.time(), 1))
        if request.method == "GET":
            used.append((time.time(), int(response.headers.get("content-length") or 0)))
    return response
