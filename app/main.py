import gzip
import hashlib
import os
import shutil
import time
import uuid
import json
import zipfile
import tarfile
import tempfile
import asyncio
from contextlib import asynccontextmanager
import socket
import ipaddress
from urllib.parse import urlparse, unquote, urljoin
import httpx
from collections import deque
from pathlib import Path
from pydantic import BaseModel
from fastapi import FastAPI, Request, File, UploadFile, HTTPException, Form
from starlette.background import BackgroundTask
from fastapi.responses import StreamingResponse, HTMLResponse, Response, PlainTextResponse, RedirectResponse, FileResponse
from .fast_html import FastTemplates
from .thumbs import router as thumbs_router
from .fast_tree import tree_payload, shell_payload, json_response

from .storage import (
    is_file,
    get_path_info,
    _get_full_tree,
    list_directory,
    list_files_recursive,
    upload_temp_file,
    upload_folder_scoped,
    repo_stats,
    search_files,
    write_batch_manifest,
    get_batch_manifest,
    HF_BUCKET_ID,
    bucket_url,
    auth_headers,
    format_size,
)
from .gh_oidc import verify_actions_token
from .shortener import shorten_url, get_destination_url
from .status import router as status_router
from .upload_guard import get_client_ip, inspect_upload, is_video_upload, check_uploader
from .stats import router as stats_router
from .guard import router as guard_router, protect_downloads
from .admin import (router as admin_router, record_upload, is_banned, is_owner, gh_check, gh_record,
                    friends_required, friend_from_request,
                    login_next, GITHUB_LOGIN_ON)
from . import bandwidth, embeds

app = FastAPI()
app.include_router(thumbs_router)
app.include_router(admin_router)
app.include_router(status_router)
app.include_router(stats_router)
app.include_router(guard_router)
app.include_router(embeds.router)
app.middleware("http")(protect_downloads)
app.middleware("http")(bandwidth.meter)  # added last, so it is outermost and sees every byte sent
app.include_router(bandwidth.router)
templates = FastTemplates(directory="app/templates")

STATIC_DIR = Path(__file__).parent / "static"
_NO_STORE_FILES = {"manifest.json", "sw.js"}
_REVALIDATE_FILES = {"prefetch.js", "fasttree.js", "pane.js", "listing.js", "videoguard.js", "owner.js", "notice.js", "app.css", "app.js"}


def _asset_version() -> str:
    """Short content hash of the UI's own stylesheet and scripts, used as ?v= so a deploy is never paired with stale files."""
    h = hashlib.sha1()
    for name in ("app.css", "app.js", "pane.js", "listing.js", "videoguard.js", "owner.js", "notice.js"):
        try:
            h.update((STATIC_DIR / name).read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:10]


templates.env.globals["asset_v"] = _asset_version()


def _og_logo_version() -> str:
    """Content hash of the link-preview logo, appended to its URL so Discord and others refetch it after it changes."""
    try:
        return hashlib.sha1((STATIC_DIR / "icons" / "og-logo.png").read_bytes()).hexdigest()[:8]
    except OSError:
        return "0"


templates.env.globals["og_logo_v"] = _og_logo_version()


def _icon_version() -> str:
    """Content hash of all app icons. Browsers and installed PWAs only refetch an icon when its URL changes."""
    h = hashlib.sha1()
    for path in sorted((STATIC_DIR / "icons").iterdir()):
        h.update(path.read_bytes())
    return h.hexdigest()[:8]


ICON_VERSION = _icon_version()
templates.env.globals["icon_v"] = ICON_VERSION

# Render sets RENDER_GIT_COMMIT on every deploy; the footer shows it when present.
templates.env.globals["commit_sha"] = os.getenv("RENDER_GIT_COMMIT", "").strip()


def _parse_emoji_ids(raw: str) -> dict:
    """DISCORD_EMOJI_IDS="download=123,raw=456,open=789,folder=1,zip=2" -> {name: id}."""
    out = {}
    for part in raw.split(","):
        name, _, eid = part.strip().partition("=")
        if name and eid.strip().isdigit():
            out[name.strip()] = eid.strip()
    return out


_DISCORD_EMOJI = _parse_emoji_ids(os.getenv("DISCORD_EMOJI_IDS", ""))


def _discord_button(label: str, url: str, icon: str | None = None) -> dict:
    """A link-style button for the Discord component embed; gets a custom-emoji icon when its ID is configured."""
    button = {"type": 2, "style": 5, "label": label, "url": url}
    if icon and icon in _DISCORD_EMOJI:
        button["emoji"] = {"id": _DISCORD_EMOJI[icon], "name": f"cdn_{icon}"}
    return button


def _discord_link(text: str, url: str) -> str:
    """Bold, hyperlinked title in Discord markdown (brackets in the name are escaped)."""
    safe = text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    return f"**[{safe}]({url})**"


templates.env.globals["discord_button"] = _discord_button


def _discord_title(text: str, url: str) -> str:
    """Hyperlinked heading line (### [text](url)) for the top of a Discord component embed."""
    return "### " + _discord_link(text, url)[2:-2]


templates.env.globals["discord_title"] = _discord_title
templates.env.globals["discord_link"] = _discord_link


_GZ_CACHE: dict = {}
_GZ_CACHE_ORDER: list[tuple] = []  # LRU order for eviction
_GZ_CACHE_MAX = 50  # static files are few; this is plenty


def _gzipped(path: Path) -> bytes:
    """gzip of a static file, kept in memory (a few files, keyed by mtime so a redeploy is picked up)."""
    key = (path.name, path.stat().st_mtime_ns)
    data = _GZ_CACHE.get(key)
    if data is None:
        data = _GZ_CACHE[key] = gzip.compress(path.read_bytes(), 9)
        _GZ_CACHE_ORDER.append(key)
        if len(_GZ_CACHE) > _GZ_CACHE_MAX:
            oldest = _GZ_CACHE_ORDER.pop(0)
            _GZ_CACHE.pop(oldest, None)
    else:
        # Move to end (most recently used)
        if key in _GZ_CACHE_ORDER:
            _GZ_CACHE_ORDER.remove(key)
        _GZ_CACHE_ORDER.append(key)
    return data


@app.get("/static/{filename}")
async def static_no_cache_root(filename: str, request: Request):
    if filename in _NO_STORE_FILES:
        cache_control = "no-store, no-cache, must-revalidate, max-age=0"
    elif filename in _REVALIDATE_FILES:
        # Short cache: full page loads don't re-download it, and a deploy still shows up within minutes.
        cache_control = "public, max-age=300"
    else:
        raise HTTPException(status_code=404)
    file_path = STATIC_DIR / filename
    if not file_path.is_file():
        raise HTTPException(status_code=404)
    if filename == "manifest.json":
        manifest = json.loads(file_path.read_text(encoding="utf-8"))
        for entry in manifest["icons"]:
            entry["src"] += f"?v={ICON_VERSION}"
        return Response(json.dumps(manifest), media_type="application/manifest+json", headers={"Cache-Control": cache_control})
    if filename in _REVALIDATE_FILES and "gzip" in request.headers.get("accept-encoding", "").lower():
        media = "text/css" if filename.endswith(".css") else "text/javascript"
        return Response(
            _gzipped(file_path),
            media_type=f"{media}; charset=utf-8",
            headers={"Cache-Control": cache_control, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
        )
    return FileResponse(file_path, headers={"Cache-Control": cache_control})


@app.get("/static/icons/{filename}")
async def static_icons(filename: str):
    file_path = STATIC_DIR / "icons" / filename
    if not file_path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(
        file_path,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/static/fonts/{filename}")
async def static_fonts(filename: str):
    file_path = STATIC_DIR / "fonts" / filename
    if not filename.endswith(".woff2") or not file_path.is_file():
        raise HTTPException(status_code=404)
    # file names carry the weight and never change in place, so browsers can keep them for a year
    return FileResponse(file_path, media_type="font/woff2", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/favicon.ico")
async def favicon():
    return FileResponse(
        STATIC_DIR / "favicon.ico",
        headers={"Cache-Control": "public, max-age=86400"},
    )


CDN_BASE_URL = os.getenv("CDN_BASE_URL", "https://cdn.amit.is-a.dev")
if os.getenv("IS_PULL_REQUEST", "").lower() == "true" and os.getenv("RENDER_EXTERNAL_URL"):
    # Render PR preview: build links (card image, buttons) from the preview's own URL, not the live site's.
    CDN_BASE_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
RAW_DOMAIN = os.getenv("RAW_DOMAIN", "raw.cdn.amit.is-a.dev")
RAW_BASE_URL = os.getenv("RAW_BASE_URL", f"https://{RAW_DOMAIN}")
RAW_PREFIX = "raw/"


async def render_context(extra: dict) -> dict:
    stats = await repo_stats()
    ctx = dict(extra)
    ctx["repo_file_count"] = stats["file_count"] if stats else None
    ctx["repo_size_str"] = stats["size_str"] if stats else None
    ctx.setdefault("cdn_base_url", CDN_BASE_URL)
    ctx.setdefault("raw_base_url", RAW_BASE_URL)
    return ctx


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: HTTPException):
    if request.url.hostname == RAW_DOMAIN:
        return PlainTextResponse("404: File Not Found", status_code=404)
    ctx = await render_context({"page": "404"})
    return templates.TemplateResponse(request, "index.html", ctx, status_code=404)


# One long-lived client for proxying files from Hugging Face. Reusing it keeps the TLS connection to
# Hugging Face open (keep-alive), so a request no longer pays for a fresh handshake every time.
_proxy_client = httpx.AsyncClient(
    follow_redirects=True,
    timeout=httpx.Timeout(30.0, connect=10.0),
    limits=httpx.Limits(max_keepalive_connections=20, max_connections=100, keepalive_expiry=60.0),
)


@app.on_event("shutdown")
async def _close_proxy_client():
    await bandwidth.save()
    await _proxy_client.aclose()


async def _proxy_stream(r: httpx.Response):
    try:
        async for chunk in r.aiter_raw():
            yield chunk
    finally:
        await r.aclose()


_WEB_ASSET_MIME_TYPES = {
    ".css": "text/css",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".xml": "application/xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".wasm": "application/wasm",
    ".webmanifest": "application/manifest+json",
    ".map": "application/json",
}

def _resolve_content_type(filename: str, upstream_content_type: str | None) -> str | None:
    """
    Hugging Face's resolve/ endpoint (and GitHub's raw.githubusercontent.com, for
    that matter) often serves files it doesn't specially recognize back as
    text/plain or application/octet-stream. Combined with X-Content-Type-Options:
    nosniff below, that makes browsers refuse to apply a .css file as a stylesheet
    or run a .js file as a script - the Content-Type has to be right, not just
    close. Override it from the file extension for the asset types this actually
    breaks, rather than trusting whatever the upstream sent.
    """
    ext = "." + filename.rsplit(".", 1)[-1] if "." in filename else ""
    if ext in (".md", ".txt"):
        return "text/plain; charset=utf-8"
    mime = _WEB_ASSET_MIME_TYPES.get(ext)
    if mime:
        if mime.startswith("text/") or mime in ("application/json", "application/xml", "application/manifest+json"):
            return f"{mime}; charset=utf-8"
        return mime
    return upstream_content_type

# Corner badge added to HTML pages served from the raw domain. Only .html/.htm files get it: injecting
# markup into images, scripts, stylesheets or JSON would corrupt them (the site itself loads assets from here).
_RAW_WATERMARK = (
    '<a id="cdn-wm" href="{href}" target="_blank" rel="noopener" style="position:fixed;right:12px;bottom:12px;'
    'z-index:2147483647;display:inline-block;padding:6px 10px;border-radius:999px;background:rgba(18,18,19,.88);'
    'border:1px solid #333336;color:#a9a9b0;font:12px/1 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;'
    'text-decoration:none;opacity:.85">Powered by <b style="color:#eee;font-weight:600">amit/cdn</b></a>'
)
_RAW_WATERMARK_EXTS = (".html", ".htm")
_RAW_WATERMARK_MAX_BYTES = 5 * 1024 * 1024

# HTML pages on the raw domain are shown as plain text unless the link ends in ?viewhtml=true.
# With the flag, pages from the owner's own folders (HTML_TRUSTED_PREFIXES) run normally; anything else
# (uploads, third-party, other people's GitHub syncs) is shown as a static page with scripts blocked, so the
# CDN can't be used to host a game or app.
_HTML_EXTS = (".html", ".htm", ".xhtml")
HTML_TRUSTED_PREFIXES = tuple(
    p.strip().strip("/").lower() + "/"
    for p in os.getenv("HTML_TRUSTED_PREFIXES", "notamitgamer/").split(",")
    if p.strip().strip("/")
)
_STATIC_ONLY_CSP = "sandbox; default-src 'none'; img-src * data:; media-src *; font-src *; style-src * 'unsafe-inline'"


def _html_trusted(path: str) -> bool:
    return path.strip("/").lower().startswith(HTML_TRUSTED_PREFIXES)


def _inject_watermark(html: bytes, href: str) -> bytes:
    snippet = _RAW_WATERMARK.format(href=href).encode()
    idx = html.lower().rfind(b"</body>")
    if idx == -1:
        return html + snippet
    return html[:idx] + snippet + html[idx:]


async def stream_raw(path: str, request: Request):
    hf_url = bucket_url(path)
    client = _proxy_client
    req_headers = dict(auth_headers())
    range_header = request.headers.get("range")
    filename = path.split("/")[-1].lower()
    is_html = filename.endswith(_HTML_EXTS)
    view_html = is_html and request.query_params.get("viewhtml", "").lower() in ("1", "true")
    watermark = view_html and filename.endswith(_RAW_WATERMARK_EXTS)
    if range_header and not watermark:
        req_headers["Range"] = range_header
    req = client.build_request("GET", hf_url, headers=req_headers)
    r = await client.send(req, stream=True)

    if r.status_code not in (200, 206):
        await r.aclose()
        raise HTTPException(status_code=404, detail="File not found")

    headers = {
        "Access-Control-Allow-Origin": "*",
        # Short cache so an overwritten file shows up within ~10 seconds (a year made stale copies stick).
        "Cache-Control": "public, max-age=10",
        "X-Content-Type-Options": "nosniff",
        "Accept-Ranges": "bytes",
    }

    for h in ["Content-Type", "Content-Encoding", "Content-Length", "Etag", "Content-Range"]:
        if h in r.headers:
            headers[h] = r.headers[h]

    resolved_type = _resolve_content_type(filename, headers.get("Content-Type"))
    if resolved_type:
        headers["Content-Type"] = resolved_type

    if is_html and not view_html:
        headers["Content-Type"] = "text/plain; charset=utf-8"
    elif (is_html or filename.endswith(".svg")) and not _html_trusted(path):
        headers["Content-Security-Policy"] = _STATIC_ONLY_CSP

    if watermark and r.status_code == 200 and int(r.headers.get("Content-Length") or 0) <= _RAW_WATERMARK_MAX_BYTES:
        try:
            body = _inject_watermark(await r.aread(), CDN_BASE_URL)
        finally:
            await r.aclose()
        for h in ("Content-Encoding", "Content-Length", "Etag", "Content-Range"):
            headers.pop(h, None)
        return Response(body, status_code=200, headers=headers)

    return StreamingResponse(
        _proxy_stream(r),
        status_code=r.status_code,
        headers=headers,
    )


@app.get("/api/get/{path:path}")
async def download_file(path: str, request: Request):
    hf_url = bucket_url(path)
    client = _proxy_client
    req_headers = dict(auth_headers())
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header
    req = client.build_request("GET", hf_url, headers=req_headers)
    r = await client.send(req, stream=True)

    if r.status_code not in (200, 206):
        await r.aclose()
        raise HTTPException(status_code=404, detail="Not found")

    filename = path.split("/")[-1]
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Type": _resolve_content_type(filename.lower(), r.headers.get("Content-Type")) or "application/octet-stream",
        "Accept-Ranges": "bytes",
    }

    for h in ["Content-Length", "Content-Encoding", "Etag", "Content-Range"]:
        if h in r.headers:
            headers[h] = r.headers[h]

    return StreamingResponse(
        _proxy_stream(r),
        status_code=r.status_code,
        headers=headers,
    )


UPLOAD_LIMIT_PER_HOUR = 200 * 1024 * 1024        # file uploads (/api/put), per IP
URL_UPLOAD_LIMIT_PER_HOUR = 50 * 1024 * 1024     # uploads from a link (/api/put-url), per IP


class _UploadRateLimiter:
    """Sliding one-hour window of uploaded bytes, per key (the client IP). No per-minute limit."""

    def __init__(self, per_hour: int, name: str = "Upload"):
        self.per_hour = per_hour
        self.name = name
        self._usage: dict[str, deque] = {}

    def check_and_record(self, key: str, size: int):
        now = time.time()
        if size > self.per_hour:  # can never fit, so don't say "try again later"
            raise HTTPException(
                status_code=413,
                detail=f"File too large (limit {format_size(self.per_hour)} per file).",
            )
        dq = self._usage.setdefault(key, deque())
        while dq and now - dq[0][0] > 3600:
            dq.popleft()
        if sum(s for _, s in dq) + size > self.per_hour:
            raise HTTPException(
                status_code=429,
                detail=f"{self.name} rate limit exceeded: {format_size(self.per_hour)}/hour. Try again later.",
            )
        dq.append((now, size))
        if len(self._usage) > 10000:  # drop idle clients so the table can't grow forever
            self._usage = {k: v for k, v in self._usage.items() if v and now - v[-1][0] <= 3600}


_upload_limiter = _UploadRateLimiter(UPLOAD_LIMIT_PER_HOUR, "Upload")
_url_upload_limiter = _UploadRateLimiter(URL_UPLOAD_LIMIT_PER_HOUR, "URL upload")


class _CountRateLimiter:
    """Sliding-window request counter per key (e.g. per client IP)."""

    def __init__(self, per_minute: int, per_hour: int):
        self.per_minute = per_minute
        self.per_hour = per_hour
        self._hits: dict[str, deque] = {}

    def check_and_record(self, key: str):
        now = time.time()
        dq = self._hits.setdefault(key, deque())
        while dq and now - dq[0] > 3600:
            dq.popleft()
        if sum(1 for t in dq if now - t <= 60) >= self.per_minute:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded: {self.per_minute} requests/minute. Try again shortly.",
            )
        if len(dq) >= self.per_hour:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded: {self.per_hour} requests/hour. Try again later.",
            )
        dq.append(now)
        if len(self._hits) > 10000:
            self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] <= 3600}


_shorten_limiter = _CountRateLimiter(per_minute=10, per_hour=50)
SHORTEN_MAX_URL_LENGTH = 2048
BATCH_MIN_FILES = 2
PUBLIC_UPLOAD_FOLDERS = {"uploads", "third-party"}
# "github-attachment" is write-only via the API: not in the upload page, error messages or docs, and hidden from
# listings/search/stats (storage._HIDDEN_PREFIXES). Files in it are still reachable by direct link.
ALLOWED_UPLOAD_FOLDERS = PUBLIC_UPLOAD_FOLDERS | {"github-attachment"}


def _validate_folder(folder: str, owner: bool = False) -> str:
    folder = (folder or "uploads").strip().strip("/")
    if owner:  # the logged-in owner may write to any folder, except internal "_..." ones
        parts = folder.split("/")
        if "\\" in folder or any(p in ("", ".", "..") for p in parts) or parts[0].startswith("_"):
            raise HTTPException(status_code=400, detail="Invalid or protected folder.")
        return folder
    if folder not in ALLOWED_UPLOAD_FOLDERS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid folder. Must be one of: {', '.join(sorted(PUBLIC_UPLOAD_FOLDERS))}.",
        )
    return folder


@app.post("/api/put")
async def handle_upload(
    request: Request,
    files: list[UploadFile] = File(...),
    folder: str = Form("uploads"),
):
    owner = is_owner(request)
    folder = _validate_folder(folder, owner)
    client_ip = get_client_ip(request)
    results = []

    for file in files:
        temp_path = f"/tmp/{uuid.uuid4()}"

        with open(temp_path, "wb") as f:
            shutil.copyfileobj(file.file, f)

        size = os.path.getsize(temp_path)

        try:
            guard_ctx = await inspect_upload(request, file.filename, temp_path, size, folder, "file")
            if not owner:
                _upload_limiter.check_and_record(client_ip, size)
        except HTTPException:
            os.remove(temp_path)
            raise

        try:
            hf_path = await upload_temp_file(temp_path, file.filename, folder)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

        await record_upload(guard_ctx, hf_path)

        results.append({
            "filename": file.filename,
            "hf_path": hf_path,
            "size": size,
            "cdn_url": f"{CDN_BASE_URL}/{hf_path}",
            "raw_url": f"{RAW_BASE_URL}/{hf_path}",
        })

    response = {"files": results}

    if len(results) >= BATCH_MIN_FILES:
        batch_id = uuid.uuid4().hex[:10]
        await write_batch_manifest(batch_id, results)
        response["batch_id"] = batch_id
        response["batch_url"] = f"{CDN_BASE_URL}/pack/{batch_id}"

    return response


def _safe_extract_tar(tar: tarfile.TarFile, dest: str):
    dest_real = os.path.realpath(dest)

    for member in tar.getmembers():
        member_path = os.path.realpath(os.path.join(dest, member.name))

        if not member_path.startswith(dest_real + os.sep) and member_path != dest_real:
            raise HTTPException(
                status_code=400,
                detail="Archive contains an unsafe path.",
            )

        if member.issym() or member.islnk():
            raise HTTPException(
                status_code=400,
                detail="Archive contains symlinks, which are not allowed.",
            )

    tar.extractall(dest)


@app.get("/gh-sync")
async def gh_sync_docs(request: Request):
    return templates.TemplateResponse(
        request,
        "gh_sync_docs.html",
        {"page": "gh-sync"},
    )


@app.get("/documentation")
async def documentation(request: Request):
    return templates.TemplateResponse(
        request,
        "documentation.html",
        {"page": "documentation"},
    )


@app.post("/api/gh-sync")
async def gh_sync(
    request: Request,
    token: str = Form(...),
    archive: UploadFile = File(...),
):
    claims = verify_actions_token(token)
    owner, repo = claims["owner"], claims["repo"]
    client_ip = get_client_ip(request)

    if await is_banned(client_ip):
        raise HTTPException(status_code=403, detail="You are banned from this CDN.")
    await gh_check(owner, claims["owner_id"])

    archive.file.seek(0, os.SEEK_END)
    archive_size = archive.file.tell()
    archive.file.seek(0)
    if archive_size > GH_SYNC_MAX_ARCHIVE_BYTES:  # checked before anything is read into memory
        raise HTTPException(
            status_code=413,
            detail=f"Archive too large (limit {format_size(GH_SYNC_MAX_ARCHIVE_BYTES)} after compression).",
        )

    with tempfile.TemporaryDirectory() as tmp_upload, tempfile.TemporaryDirectory() as tmp_extract:
        archive_path = os.path.join(tmp_upload, "payload.tar.gz")

        with open(archive_path, "wb") as f:
            shutil.copyfileobj(archive.file, f)  # streamed to disk, never held in memory

        try:
            with tarfile.open(archive_path, "r:gz") as tar:
                _safe_extract_tar(tar, tmp_extract)
        except tarfile.TarError:
            raise HTTPException(
                status_code=400,
                detail="Could not read archive (expected a .tar.gz).",
            )

        for root, _dirs, names in os.walk(tmp_extract):
            for name in names:
                full = os.path.join(root, name)
                if is_video_upload(name, full):
                    raise HTTPException(
                        status_code=415,
                        detail=f"Video files are not allowed on this CDN (found {name}). Nothing was synced.",
                    )

        dest_prefix = await upload_folder_scoped(
            tmp_extract,
            owner,
            repo,
        )

    await gh_record(owner, claims["owner_id"], repo, claims["actor"], client_ip, archive_size, dest_prefix)

    return {
        "synced_to": dest_prefix,
        "cdn_url": f"{CDN_BASE_URL}/{dest_prefix}/",
        "raw_url_prefix": f"{RAW_BASE_URL}/{dest_prefix}/",
        "note": "cdn_url is the browsable folder listing. raw_url_prefix isn't a link by itself - append an individual filename to it to get that file's direct raw URL.",
        "ref": claims["ref"],
    }


async def _signed_in(request: Request) -> bool:
    """May this visitor see the upload and shortener pages? Everyone may when there is no dashboard."""
    return not friends_required() or is_owner(request) or bool(await friend_from_request(request))


def _private(response):
    """A sign-in-only page must not be reused from cache after signing out."""
    if friends_required():
        response.headers["Cache-Control"] = "no-store"
    return response


def _to_login(page: str) -> RedirectResponse:
    return RedirectResponse(f"/login?next={page}", status_code=303, headers={"Cache-Control": "no-store"})


@app.get("/login")
async def login_page(request: Request, next: str = "", e: str = ""):
    target = login_next(next)
    if await _signed_in(request):
        if target.startswith("/admin") and not is_owner(request):
            target = "/new"
        return RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
    ctx = await render_context({"page": "login", "next": target, "error": e[:200], "asked": bool(next),
                                "github_login": GITHUB_LOGIN_ON})
    response = templates.TemplateResponse(request, "login.html", ctx)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/shorten")
async def url_shortener_page(request: Request):
    if not await _signed_in(request):
        return _to_login("/shorten")
    ctx = await render_context({"page": "shorten"})
    response = templates.TemplateResponse(request, "url_shortener.html", ctx)
    return _private(response)


class ShortenRequest(BaseModel):
    url: str


@app.post("/api/shorten")
async def api_shorten(request: Request, body: ShortenRequest):
    url = body.url.strip()
    if len(url) > SHORTEN_MAX_URL_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"URL too long (max {SHORTEN_MAX_URL_LENGTH} characters).",
        )
    client_ip = get_client_ip(request)
    if await is_banned(client_ip):
        raise HTTPException(status_code=403, detail="You are banned from this CDN.")
    if friends_required() and not is_owner(request) and not await friend_from_request(request):
        raise HTTPException(
            status_code=403,
            detail="Short links need an upload token. Paste yours on the Upload page first.",
        )
    _shorten_limiter.check_and_record(client_ip)
    _assert_public_url(url)
    short_id = await shorten_url(url)

    return {
        "id": short_id,
        "masked_url": f"{CDN_BASE_URL}/mask/{short_id}",
    }


@app.get("/mask/{short_id}")
async def mask_redirect(request: Request, short_id: str):
    destination = await get_destination_url(short_id)

    if destination is None:
        raise HTTPException(
            status_code=404,
            detail="Short URL not found",
        )

    # Mark visits to our own file pages so they show the details card (app.js).
    if destination.startswith(CDN_BASE_URL + "/") and "?" not in destination and "#" not in destination:
        destination += "?shared"

    return RedirectResponse(
        destination,
        status_code=307,
        headers={"Referrer-Policy": "no-referrer"},
    )


_MAX_URL_UPLOAD_BYTES = URL_UPLOAD_LIMIT_PER_HOUR
GH_SYNC_MAX_ARCHIVE_BYTES = 200 * 1024 * 1024    # GitHub sync: compressed .tar.gz size (no rate limit)


def _assert_public_url(url: str):
    parsed = urlparse(url)

    if parsed.scheme != "https":
        raise HTTPException(
            status_code=400,
            detail="Only https:// URLs are supported.",
        )

    if not parsed.hostname:
        raise HTTPException(
            status_code=400,
            detail="Invalid URL.",
        )

    hostname_lower = parsed.hostname.lower()

    if hostname_lower == "localhost" or hostname_lower.endswith(".localhost"):
        raise HTTPException(
            status_code=400,
            detail="URLs pointing to private/internal addresses are not allowed.",
        )

    try:
        addrinfos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        raise HTTPException(
            status_code=400,
            detail="Could not resolve host.",
        )

    for family, _, _, _, sockaddr in addrinfos:
        ip = ipaddress.ip_address(sockaddr[0])

        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise HTTPException(
                status_code=400,
                detail="URLs pointing to private/internal addresses are not allowed.",
            )


_MAX_REDIRECTS = 5


@asynccontextmanager
async def _open_public_url(client: httpx.AsyncClient, url: str):
    """A streamed GET that follows redirects by hand, so every hop must be a public https address."""
    for _ in range(_MAX_REDIRECTS + 1):
        _assert_public_url(url)
        r = await client.send(client.build_request("GET", url), stream=True)
        location = r.headers.get("Location")
        if r.status_code in (301, 302, 303, 307, 308) and location:
            await r.aclose()
            url = urljoin(url, location)
            continue
        try:
            yield r
        finally:
            await r.aclose()
        return
    raise HTTPException(status_code=400, detail="Too many redirects.")


class UploadUrlRequest(BaseModel):
    url: str
    folder: str = "uploads"


@app.post("/api/put-url")
async def handle_upload_from_url(
    request: Request,
    body: UploadUrlRequest,
):
    owner = is_owner(request)
    folder = _validate_folder(body.folder, owner)
    client_ip = get_client_ip(request)
    url = body.url.strip()

    await check_uploader(request)  # before fetching anything for a stranger
    _assert_public_url(url)

    parsed = urlparse(url)
    filename = (
        os.path.basename(unquote(parsed.path))
        or f"download-{uuid.uuid4().hex[:8]}"
    )

    temp_path = f"/tmp/{uuid.uuid4()}"
    downloaded = 0

    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            async with _open_public_url(client, url) as r:
                if r.status_code != 200:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Source returned status {r.status_code}.",
                    )

                content_length = r.headers.get("Content-Length")

                if content_length and int(content_length) > _MAX_URL_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large (limit {format_size(_MAX_URL_UPLOAD_BYTES)} per fetch).",
                    )

                cd = r.headers.get("Content-Disposition", "")

                if "filename=" in cd:
                    filename = cd.split("filename=")[-1].strip('"; ') or filename

                with open(temp_path, "wb") as f:
                    async for chunk in r.aiter_bytes():
                        downloaded += len(chunk)

                        if downloaded > _MAX_URL_UPLOAD_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=f"File too large (limit {format_size(_MAX_URL_UPLOAD_BYTES)} per fetch).",
                            )

                        f.write(chunk)

        except httpx.RequestError:
            if os.path.exists(temp_path):
                os.remove(temp_path)

            raise HTTPException(
                status_code=400,
                detail="Could not fetch the URL.",
            )

        except HTTPException:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise

    try:
        guard_ctx = await inspect_upload(
            request,
            filename,
            temp_path,
            downloaded,
            folder,
            "url",
        )
        if not owner:
            _url_upload_limiter.check_and_record(
                client_ip,
                downloaded,
            )
    except HTTPException:
        os.remove(temp_path)
        raise

    try:
        hf_path = await upload_temp_file(
            temp_path,
            filename,
            folder,
        )
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

    await record_upload(guard_ctx, hf_path)

    return {
        "files": [{
            "filename": filename,
            "hf_path": hf_path,
            "size": downloaded,
            "cdn_url": f"{CDN_BASE_URL}/{hf_path}",
            "raw_url": f"{RAW_BASE_URL}/{hf_path}",
        }]
    }


@app.get("/api/pack-info/{path:path}")
async def zip_stats(path: str):
    clean_path = path.strip("/")

    try:
        files = await list_files_recursive(clean_path)
    except ValueError as e:
        raise HTTPException(
            status_code=413,
            detail=str(e),
        )

    if not files:
        raise HTTPException(
            status_code=404,
            detail="Folder is empty or not found",
        )

    total_size = sum(f["size"] for f in files)

    return {
        "file_count": len(files),
        "total_size": total_size,
        "size_str": format_size(total_size),
    }


_ZIP_CHUNK = 64 * 1024
_ZIP_TMP_PREFIX = "cdnzip-"
# Building a zip needs disk (up to ZIP_MAX_TOTAL_BYTES) but almost no RAM; two at a time keeps /tmp bounded.
_zip_slots = asyncio.Semaphore(2)


def _unlink_quiet(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _zip_arcname(f: dict, prefix_len: int) -> str:
    if f.get("filename"):  # batch zips carry the original upload name
        return f["filename"]
    if f.get("hf_path"):
        return f["hf_path"].split("/")[-1]
    return f["path"][prefix_len:]  # folder zips: path relative to the folder (prefix_len 0 = whole bucket)


@app.on_event("startup")
async def _sweep_stale_zips():
    """Remove zips left in /tmp by an instance that was killed mid-download."""
    tmp = tempfile.gettempdir()
    for name in os.listdir(tmp):
        if name.startswith(_ZIP_TMP_PREFIX):
            _unlink_quiet(os.path.join(tmp, name))


async def _create_zip_response(files: list[dict], prefix_len: int, zip_filename: str) -> StreamingResponse:
    """Build a ZIP on disk, one file at a time, and stream it back.

    Memory stays flat (about one 64 KB chunk) however big the folder is. The old version downloaded every
    file into RAM with ``r.content`` and then built the whole archive in a second in-memory buffer, which
    could reach ~1 GB and got the instance killed for exceeding its memory limit.

    Args:
        files: List of dicts with 'path' (for folder zips) or 'hf_path' (for batch zips) and optionally 'filename'
        prefix_len: Length of path prefix to strip for arcnames (0 for batches)
        zip_filename: Name of the downloaded zip file
    """
    fd, zip_path = tempfile.mkstemp(prefix=_ZIP_TMP_PREFIX, suffix=".zip")
    os.close(fd)

    try:
        async with _zip_slots:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(60.0, connect=10.0),
            ) as client:
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                    seen_names = set()
                    for f in files:
                        hf_path = f.get("hf_path") or f.get("path")
                        async with client.stream("GET", bucket_url(hf_path), headers=auth_headers()) as r:
                            if r.status_code != 200:
                                continue

                            arcname = _zip_arcname(f, prefix_len)
                            if arcname in seen_names:
                                base = (f.get("hf_path") or f["path"]).split("/")[-1].split("-")[0]
                                arcname = f"{base}-{arcname}"
                            seen_names.add(arcname)

                            with zf.open(arcname, "w", force_zip64=True) as dest:
                                async for chunk in r.aiter_bytes(_ZIP_CHUNK):
                                    dest.write(chunk)
        size = os.path.getsize(zip_path)
    except httpx.HTTPError:
        _unlink_quiet(zip_path)
        raise HTTPException(status_code=502, detail="Could not fetch every file for the ZIP. Try again.")
    except BaseException:
        _unlink_quiet(zip_path)
        raise

    def iter_zip():
        try:
            with open(zip_path, "rb") as fh:
                while chunk := fh.read(_ZIP_CHUNK):
                    yield chunk
        finally:
            _unlink_quiet(zip_path)

    return StreamingResponse(
        iter_zip(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{zip_filename}"',
            "Content-Length": str(size),
        },
        background=BackgroundTask(_unlink_quiet, zip_path),  # backup for a client that disconnects early
    )


@app.get("/api/pack/{path:path}")
async def download_zip(path: str):
    clean_path = path.strip("/")

    try:
        files = await list_files_recursive(clean_path)
    except ValueError as e:
        raise HTTPException(
            status_code=413,
            detail=str(e),
        )

    if not files:
        raise HTTPException(
            status_code=404,
            detail="Folder is empty or not found",
        )

    prefix_len = (
        len(clean_path.rstrip("/")) + 1
        if clean_path
        else 0
    )

    zip_filename = (
        clean_path.rstrip("/").split("/")[-1]
        if clean_path
        else HF_BUCKET_ID.split("/")[-1]
    ) + ".zip"

    return await _create_zip_response(files, prefix_len, zip_filename)


@app.get("/api/find")
async def api_search(q: str = ""):
    results = await search_files(q)
    return {"results": results}


@app.get("/api/tree")
async def api_tree(request: Request):
    """Every non-hidden file as [path, size], for instant folder navigation (static/fasttree.js)."""
    items = await _get_full_tree()
    if not items:
        # Storage hiccup (or an empty bucket): say so rather than hand the browser an empty tree
        # that would replace a good cached one.
        raise HTTPException(status_code=503, detail="File tree unavailable")
    payload, etag = tree_payload(items)
    return json_response(request, payload, etag)


@app.get("/api/folder")
async def api_folder(path: str = ""):
    """Files directly inside one folder, with upload times: used for the Added column and previous/next."""
    folder = path.strip("/")
    return [
        {"name": it["name"], "ts": it["ts"]}
        for it in await _get_full_tree()
        if not it["is_dir"] and it["name"] != ".gitattributes"
        and it["path"].rpartition("/")[0] == folder
    ]


@app.get("/api/shell")
async def api_shell(request: Request):
    """A folder page skeleton plus the HTML fragments the browser fills in locally."""
    ctx = {
        "cdn_base_url": CDN_BASE_URL,
        "raw_base_url": RAW_BASE_URL,
        "repo_file_count": None,   # the footer stats slot is filled in from the tree
        "repo_size_str": None,
    }
    payload, etag = shell_payload(templates.env, ctx)
    return json_response(request, payload, etag)


@app.get("/pack/{batch_id}")
async def batch_page(request: Request, batch_id: str):
    manifest = await get_batch_manifest(batch_id)

    if not manifest:
        raise HTTPException(
            status_code=404,
            detail="Batch not found",
        )

    batch_files = []

    for f in manifest.get("files", []):
        item = dict(f)
        item["size_str"] = format_size(
            f.get("size")
        )
        batch_files.append(item)

    ctx = await render_context({
        "page": "batch",
        "batch_id": batch_id,
        "batch_files": batch_files,
    })

    return templates.TemplateResponse(
        request,
        "index.html",
        ctx,
    )


@app.get("/api/pack-info-batch/{batch_id}")
async def zip_stats_batch(batch_id: str):
    manifest = await get_batch_manifest(batch_id)

    if not manifest:
        raise HTTPException(
            status_code=404,
            detail="Batch not found",
        )

    files = manifest.get("files", [])

    if not files:
        raise HTTPException(
            status_code=404,
            detail="Batch is empty",
        )

    total_size = sum(
        f.get("size", 0) or 0
        for f in files
    )

    return {
        "file_count": len(files),
        "total_size": total_size,
        "size_str": format_size(total_size),
    }


@app.get("/api/pack-batch/{batch_id}")
async def download_zip_batch(batch_id: str):
    manifest = await get_batch_manifest(batch_id)

    if not manifest:
        raise HTTPException(
            status_code=404,
            detail="Batch not found",
        )

    files = manifest.get("files", [])

    if not files:
        raise HTTPException(
            status_code=404,
            detail="Batch is empty",
        )

    return await _create_zip_response(files, 0, f"batch-{batch_id}.zip")


@app.api_route(
    "/ping",
    methods=["GET", "HEAD"],
    response_class=PlainTextResponse,
)
async def ping():
    return "Server is awake!"


@app.api_route(
    "/{path:path}",
    methods=["GET", "HEAD"],
)
async def serve(request: Request, path: str):
    clean_path = path.strip("/")

    if request.url.hostname == RAW_DOMAIN:
        if not clean_path:
            return HTMLResponse(
                "Specify a file path.",
                status_code=200,
            )

        try:
            return await stream_raw(
                clean_path,
                request,
            )
        except HTTPException as e:
            if e.status_code == 404:
                entries = await list_directory(clean_path)

                if entries:
                    return RedirectResponse(
                        f"{CDN_BASE_URL}/{clean_path}/"
                    )

            raise

    if (
        clean_path == RAW_PREFIX.rstrip("/")
        or clean_path.startswith(RAW_PREFIX)
    ):
        raw_path = clean_path[len(RAW_PREFIX):]

        if not raw_path:
            return HTMLResponse(
                "/raw/   specify a file path after this prefix.",
                status_code=200,
            )

        return RedirectResponse(
            f"{RAW_BASE_URL}/{raw_path}"
        )

    if clean_path == "new":
        if not await _signed_in(request):
            return _to_login("/new")
        ctx = await render_context({"page": "upload"})
        response = templates.TemplateResponse(request, "index.html", ctx)
        return _private(response)

    if clean_path == "find":
        ctx = await render_context({"page": "search"})
        return templates.TemplateResponse(
            request,
            "index.html",
            ctx,
        )

    if clean_path == "history":
        ctx = await render_context({"page": "history"})
        return templates.TemplateResponse(
            request,
            "index.html",
            ctx,
        )

    if clean_path == "privacy":
        ctx = await render_context({"page": "privacy"})
        return templates.TemplateResponse(
            request,
            "privacy.html",
            ctx,
        )

    if clean_path == "status":
        ctx = await render_context({"page": "status"})
        return templates.TemplateResponse(request, "status.html", ctx)

    if clean_path == "notice":
        ctx = await render_context({"page": "notice"})
        return templates.TemplateResponse(
            request,
            "notice.html",
            ctx,
        )

    if clean_path == "terms":
        ctx = await render_context({"page": "terms"})
        return templates.TemplateResponse(
            request,
            "terms.html",
            ctx,
        )

    if clean_path:
        info = await get_path_info(clean_path)

        if info["exists"]:
            filename = clean_path.split("/")[-1]
            ext = (
                filename.rsplit(".", 1)[-1].lower()
                if "." in filename
                else ""
            )

            ctx = await render_context({
                "page": "file",
                "path": clean_path,
                "filename": filename,
                "raw_base_url": RAW_BASE_URL,
                "file_ext": ext,
                "file_size_str": format_size(info["size"]),
            })

            return templates.TemplateResponse(
                request,
                "index.html",
                ctx,
            )

    items = await list_directory(clean_path)

    if clean_path and not items:
        raise HTTPException(
            status_code=404,
            detail="Not Found",
        )

    extra_ctx = {
        "page": "listing",
        "path": clean_path,
        "items": items,
        "raw_base_url": RAW_BASE_URL,
    }

    ctx = await render_context(extra_ctx)

    return templates.TemplateResponse(
        request,
        "index.html",
        ctx,
    )
