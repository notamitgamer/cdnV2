"""Small WebP thumbnails for grid views, so phones don't download full-size images.

Kept deliberately frugal for a small instance: one resize at a time, capped source size and
pixel count, and a bounded in-memory cache.
"""
from __future__ import annotations

import asyncio
import io
import time
from collections import OrderedDict

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from PIL import Image, ImageOps

from . import storage

router = APIRouter()

SIZE = 320
MAX_SOURCE_BYTES = 12 * 1024 * 1024
MAX_PIXELS = 24_000_000
MAX_ENTRIES = 300   # about 10-20 KB each
TTL = 600           # short, so a deleted or replaced file does not linger
EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

_cache: "OrderedDict[str, tuple[float, bytes]]" = OrderedDict()
_one_at_a_time = asyncio.Semaphore(1)


def make_thumbnail(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as im:
        if im.width * im.height > MAX_PIXELS:
            raise ValueError("image too large")
        im.draft("RGB", (SIZE, SIZE))  # lets JPEG decode at a fraction of full size
        out = ImageOps.exif_transpose(im)
        out.thumbnail((SIZE, SIZE))
        if out.mode not in ("RGB", "RGBA"):
            out = out.convert("RGBA")
        buf = io.BytesIO()
        out.save(buf, "WEBP", quality=70)
        return buf.getvalue()


async def _source(path: str) -> bytes:
    info = await storage.get_file_info(path)
    if not info["exists"] or not info["size"] or info["size"] > MAX_SOURCE_BYTES:
        raise HTTPException(status_code=404, detail="No thumbnail")
    async with storage.httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
        r = await client.get(storage.bucket_url(path), headers=storage.auth_headers())
    if r.status_code != 200:
        raise HTTPException(status_code=404, detail="No thumbnail")
    return r.content


@router.get("/api/thumb/{path:path}")
async def thumbnail(path: str):
    if storage._is_hidden_path(path) or ".." in path.split("/") or not path.lower().endswith(EXTENSIONS):
        raise HTTPException(status_code=404, detail="No thumbnail")
    hit = _cache.get(path)
    if not hit or hit[0] < time.time():
        async with _one_at_a_time:
            data = await _source(path)
            try:
                thumb = await asyncio.to_thread(make_thumbnail, data)
            except Exception:
                raise HTTPException(status_code=404, detail="No thumbnail")
        hit = _cache[path] = (time.time() + TTL, thumb)
        while len(_cache) > MAX_ENTRIES:
            _cache.popitem(last=False)
    return Response(hit[1], media_type="image/webp", headers={"Cache-Control": "public, max-age=600"})
