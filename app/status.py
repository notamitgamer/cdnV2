"""Public status page data, read from UptimeRobot with a read-only API key. Also serves robots.txt."""
import asyncio
import os
import time

import httpx
from fastapi import APIRouter
from fastapi.responses import JSONResponse, PlainTextResponse

# Committed on purpose: this is a READ-ONLY UptimeRobot key ("ur" prefix). It cannot create, change or delete
# anything, but anyone holding it can list this account's monitors (including their URLs).
# Self-hosters: set UPTIMEROBOT_API_KEY to your own read-only key. Never put a main key here.
API_KEY = os.getenv("UPTIMEROBOT_API_KEY") or "ur3060157-b73391d3c9aba1d55420b2ec"
CACHE_SECONDS = 60
_STATES = {0: "paused", 1: "pending", 2: "up", 8: "degraded", 9: "down"}
_cache = {"t": 0.0, "data": None}
_lock = asyncio.Lock()
router = APIRouter()

# Crawlers that walk every file use up the host's bandwidth. Link preview bots stay allowed.
_ROBOTS_TXT = """User-agent: Discordbot
User-agent: Twitterbot
User-agent: facebookexternalhit
Allow: /

User-agent: *
Disallow: /
"""


@router.api_route("/robots.txt", methods=["GET", "HEAD"])
async def robots_txt():
    return PlainTextResponse(_ROBOTS_TXT, headers={"Cache-Control": "public, max-age=86400"})


async def _fetch() -> list:
    async with httpx.AsyncClient(timeout=10.0) as c:
        r = await c.post("https://api.uptimerobot.com/v2/getMonitors",
                         data={"api_key": API_KEY, "format": "json", "custom_uptime_ratios": "1-7-30"})
    body = r.json()
    if body.get("stat") != "ok":
        raise ValueError("UptimeRobot refused the request")
    out = []
    for m in body.get("monitors", []):  # names and figures only: monitor URLs can be private
        ratios = (m.get("custom_uptime_ratio") or "").split("-")
        out.append({"name": m.get("friendly_name", ""), "state": _STATES.get(m.get("status"), "pending"),
                    "uptime": ratios if len(ratios) == 3 else []})
    return out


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
