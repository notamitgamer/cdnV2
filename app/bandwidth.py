"""Site-wide bandwidth: how much is sent each day, which files send it, and a daily cap.

Counts the bytes actually sent. They are kept in memory and saved (encrypted, like the admin
state) to _admin/bandwidth.enc every few minutes and on shutdown, so a restart keeps the totals.
With the admin dashboard off nothing is saved.
"""
import asyncio
import json
import os
import time

import httpx
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Request

from . import admin
from .storage import _do_upload_bytes, auth_headers, bucket_url

MB = 1024 * 1024
# Everyone's downloads together. 160 MB a day stays under 5 GB a month.
DAILY_CAP = int(os.getenv("TOTAL_MB_PER_DAY", "160")) * MB
MONTHLY_QUOTA = int(os.getenv("MONTHLY_QUOTA_GB", "5")) * 1024 * MB
STATE_PATH = "_admin/bandwidth.enc"
KEEP_DAYS = 35
MAX_FILES_PER_DAY = 300
SAVE_EVERY = 300
RAW_DOMAIN = os.getenv("RAW_DOMAIN", "raw.cdn.amit.is-a.dev")

router = APIRouter()
_days: dict[str, dict] = {}  # "2026-12-28" -> {"total": bytes, "files": {path: bytes}}
_loaded = False
_dirty = False
_next_save = 0.0
_retry_at = 0.0
_lock = asyncio.Lock()
_tasks: set = set()


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def used_today() -> int:
    return _days.get(_today(), {}).get("total", 0)


def over_cap() -> bool:
    return DAILY_CAP > 0 and used_today() >= DAILY_CAP


def seconds_to_reset() -> int:
    return 86400 - int(time.time()) % 86400


def add(path: str | None, size: int) -> None:
    """Count `size` sent bytes; `path` names the file they belong to, if it was a file."""
    global _dirty
    if size <= 0:
        return
    day = _days.setdefault(_today(), {"total": 0, "files": {}})
    day["total"] += size
    if path:
        files = day["files"]
        files[path] = files.get(path, 0) + size
        if len(files) > MAX_FILES_PER_DAY * 2:  # many one-off paths can't grow it forever
            day["files"] = dict(sorted(files.items(), key=lambda kv: kv[1], reverse=True)[:MAX_FILES_PER_DAY])
    for old in sorted(_days)[:-KEEP_DAYS]:
        del _days[old]
    _dirty = True


async def load() -> bool:
    """Merge the saved totals in, once. Saving waits for this so history is never overwritten."""
    global _loaded, _retry_at
    if _loaded or not admin.enabled():
        return _loaded
    if time.time() < _retry_at:
        return False
    async with _lock:
        if _loaded:
            return True
        _retry_at = time.time() + 60
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as c:
                r = await c.get(bucket_url(STATE_PATH), headers=auth_headers())
            if r.status_code == 404:
                saved = {}
            elif r.status_code == 200:
                saved = json.loads(admin._fernet().decrypt(r.content))
            else:
                return False
        except (httpx.HTTPError, InvalidToken, ValueError):
            return False
        for date, old in saved.items():
            day = _days.setdefault(date, {"total": 0, "files": {}})
            day["total"] += old.get("total", 0)
            for path, size in old.get("files", {}).items():
                day["files"][path] = day["files"].get(path, 0) + size
        _loaded = True
    return True


async def save() -> None:
    global _dirty
    if not (_dirty and await load()):
        return
    _dirty = False
    blob = admin._fernet().encrypt(json.dumps(_days).encode())
    try:
        await asyncio.to_thread(_do_upload_bytes, blob, STATE_PATH)
    except Exception:
        _dirty = True


def _save_later() -> None:
    global _next_save
    if time.time() < _next_save or not admin.enabled():
        return
    _next_save = time.time() + SAVE_EVERY
    task = asyncio.create_task(save())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _file_of(request: Request, status: int) -> str | None:
    if status not in (200, 206):
        return None
    path = request.url.path
    if request.url.hostname == RAW_DOMAIN:
        return path.strip("/") or None
    for prefix in ("/api/get/", "/api/thumb/", "/api/pack-batch/", "/api/pack/"):
        if path.startswith(prefix):
            name = path.removeprefix(prefix).strip("/")
            return f"zip: {name or 'everything'}" if "pack" in prefix else name
    return None


async def meter(request: Request, call_next):
    await load()
    response = await call_next(request)
    if request.method == "HEAD":
        return response
    path = _file_of(request, response.status_code)
    body = response.body_iterator

    async def counted():
        try:
            async for chunk in body:
                add(path, len(chunk))
                yield chunk
        finally:
            _save_later()

    response.body_iterator = counted()
    return response


@router.get("/api/admin/bandwidth")
async def report(request: Request):
    admin._require_admin(request)
    await load()
    month = _today()[:7]
    top: dict[str, int] = {}
    for date, day in _days.items():
        if date.startswith(month):
            for path, size in day["files"].items():
                top[path] = top.get(path, 0) + size
    return {
        "today": used_today(),
        "cap": DAILY_CAP,
        "month": sum(d["total"] for k, d in _days.items() if k.startswith(month)),
        "quota": MONTHLY_QUOTA,
        "saved": _loaded,
        "days": [[k, _days[k]["total"]] for k in sorted(_days, reverse=True)[:14]],
        "top": sorted(top.items(), key=lambda kv: kv[1], reverse=True)[:15],
    }
