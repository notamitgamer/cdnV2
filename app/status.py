"""Public status page data, read from UptimeRobot with a read-only API key. Also serves robots.txt."""
import asyncio
import os
import time
from urllib.parse import quote, urlparse
from xml.sax.saxutils import escape

import httpx
from fastapi import APIRouter
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from .storage import _get_full_tree

# Committed on purpose: this is a READ-ONLY UptimeRobot key ("ur" prefix). It cannot create, change or delete
# anything, but anyone holding it can list this account's monitors (including their URLs).
# Self-hosters: set UPTIMEROBOT_API_KEY to your own read-only key. Never put a main key here.
API_KEY = os.getenv("UPTIMEROBOT_API_KEY") or "ur3060157-b73391d3c9aba1d55420b2ec"
CACHE_SECONDS = 60
DAYS = 90
# Only the CDN's own monitors are shown; anything else in the UptimeRobot account stays private.
_HOSTS = {h.strip().lower() for h in os.getenv("STATUS_HOSTS", "cdn.amit.is-a.dev,raw.cdn.amit.is-a.dev").split(",") if h.strip()}
_STATES = {0: "paused", 1: "pending", 2: "up", 8: "degraded", 9: "down"}
_cache = {"t": 0.0, "data": None}
_lock = asyncio.Lock()
router = APIRouter()

# Crawlers that walk every file use up the host's bandwidth. Link preview bots stay allowed.
_SITE = os.getenv("CDN_BASE_URL", "https://cdn.amit.is-a.dev").rstrip("/")
# Other people's uploads stay out of search results.
_UNLISTED = ("uploads", "third-party")
# Search engines may index the pages, but never fetch file contents (bandwidth).
_ROBOTS_TXT = f"""User-agent: Discordbot
User-agent: Twitterbot
User-agent: facebookexternalhit
Allow: /

User-agent: Googlebot
User-agent: Bingbot
Disallow: /raw/
Disallow: /api/
Disallow: /admin
Disallow: /uploads
Disallow: /third-party
Allow: /

User-agent: *
Disallow: /

Sitemap: {_SITE}/sitemap.xml
"""


@router.api_route("/sitemap.xml", methods=["GET", "HEAD"])
async def sitemap_xml():
    items = await _get_full_tree()
    if not items:  # an empty sitemap would look like everything was removed
        return Response(status_code=503, headers={"Retry-After": "600"})
    paths = [""] + sorted(i["path"] for i in items
                          if i["name"] != ".gitattributes" and i["path"].split("/")[0] not in _UNLISTED)
    urls = "".join(f"<url><loc>{escape(_SITE + '/' + quote(p))}</loc></url>" for p in paths[:50000])
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>')
    return Response(xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})


@router.api_route("/robots.txt", methods=["GET", "HEAD"])
async def robots_txt():
    return PlainTextResponse(_ROBOTS_TXT, headers={"Cache-Control": "public, max-age=86400"})


def _host(monitor: dict) -> str:
    url = monitor.get("url") or ""
    return (urlparse(url if "//" in url else "//" + url).hostname or "").lower()


def _label(monitor: dict) -> str:
    host = _host(monitor)
    if host.startswith("raw."):
        return "Raw file links"
    return "Website" if host in _HOSTS else monitor.get("friendly_name", "CDN")


def _ours(monitors: list) -> list:
    found = [m for m in monitors if _host(m) in _HOSTS]
    # a monitor may point at the hosting provider's address instead: fall back to its name
    return found or [m for m in monitors if "cdn" in (m.get("friendly_name") or "").lower()]


def _number(value):
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None


def _shape(monitor: dict, starts: list) -> dict:
    """Figures only: the monitor's URL and account details never leave the server."""
    created = int(monitor.get("create_datetime") or 0)
    ratios = (monitor.get("custom_uptime_ratio") or "").split("-")
    ranges = (monitor.get("custom_uptime_ranges") or "").split("-")
    days = [{"t": start, "up": _number(ranges[i]) if i < len(ranges) and start + 86400 > created else None}
            for i, start in enumerate(starts)]
    incidents = [{"t": int(log.get("datetime") or 0), "seconds": int(log.get("duration") or 0),
                  "reason": str((log.get("reason") or {}).get("detail") or "")[:80]}
                 for log in monitor.get("logs", []) if log.get("type") == 1]
    times = sorted(([int(r["datetime"]), int(r["value"])] for r in monitor.get("response_times", [])), key=lambda r: r[0])
    return {"name": _label(monitor), "state": _STATES.get(monitor.get("status"), "pending"),
            "uptime": [_number(v) for v in ratios] if len(ratios) == 4 else [], "days": days,
            "incidents": incidents, "response": times,
            "response_average": _number(monitor.get("average_response_time"))}


async def _fetch() -> list:
    now = int(time.time())
    today = now - now % 86400
    starts = [today - 86400 * i for i in range(DAYS - 1, -1, -1)]
    form = {"api_key": API_KEY, "format": "json", "custom_uptime_ratios": "1-7-30-90",
            "custom_uptime_ranges": "-".join(f"{s}_{min(s + 86400, now)}" for s in starts),
            "logs": "1", "log_types": "1-2", "logs_limit": "50",
            "response_times": "1", "response_times_limit": "288", "response_times_average": "30"}
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.post("https://api.uptimerobot.com/v2/getMonitors", data=form)
    body = r.json()
    if body.get("stat") != "ok":
        raise ValueError("UptimeRobot refused the request")
    return [_shape(m, starts) for m in _ours(body.get("monitors", []))]


@router.get("/api/status")
async def api_status():
    headers = {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"}
    if not API_KEY:
        return JSONResponse({"configured": False, "monitors": []}, headers=headers)
    async with _lock:
        if time.time() - _cache["t"] > CACHE_SECONDS:
            _cache["t"] = time.time()  # also spaces out retries after a failure
            try:
                _cache["data"] = {"configured": True, "monitors": await _fetch(), "checked": int(time.time())}
            except (httpx.HTTPError, ValueError):
                pass
    if not _cache["data"]:
        return JSONResponse({"detail": "Status is unavailable right now."}, status_code=502, headers=headers)
    return JSONResponse(_cache["data"], headers=headers)
