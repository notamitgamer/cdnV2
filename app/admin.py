"""Admin dashboard: who uploaded what, IP bans, and the GitHub-sync allowlist.

State is kept in memory and saved as ONE encrypted blob in the Hugging Face
bucket (_admin/state.enc), so it survives restarts and redeploys. The bucket can
be public, so the blob is Fernet-encrypted; the key comes from ADMIN_DATA_KEY
(preferred) or is derived from ADMIN_TOKEN. With no ADMIN_TOKEN the dashboard,
tracking, bans and the allowlist are all off.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from . import storage
from .storage import bucket_url, auth_headers, _do_upload_bytes

router = APIRouter()

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
# Sign in with GitHub (a GitHub App's OAuth client). Only this numeric GitHub user id may sign in.
# The id never changes, unlike a username, which someone else could claim after a rename.
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "").strip()
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "").strip()
ADMIN_GITHUB_ID = os.getenv("ADMIN_GITHUB_ID", "199483577").strip()
GITHUB_LOGIN_ON = bool(GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET)
_SECRET = os.getenv("ADMIN_DATA_KEY", "") or ADMIN_TOKEN
GH_ALWAYS_ALLOW = {o.strip().lower() for o in os.getenv("GH_ALWAYS_ALLOW", "notamitgamer").split(",") if o.strip()}
STATE_PATH = "_admin/state.enc"
MAX_LOG_ROWS = 2000
SAVE_INTERVAL = 30

_DEFAULT_NOTICE = {"id": 1, "on": True, "text": "Uploads are limited to token holders because of misuse.", "link": "/notice"}
_state: dict = {"log": [], "bans": {}, "gh": {}, "tokens": {}, "notice": dict(_DEFAULT_NOTICE)}
_loaded = False
_retry_at = 0.0
_load_error = ""
_dirty = False
_load_lock = asyncio.Lock()
_save_lock = asyncio.Lock()
_loop_task = None
_auth_fails: dict[str, deque] = {}
_AUTH_FAILS_MAX = 10000  # prevent unbounded growth


def enabled() -> bool:
    return bool(ADMIN_TOKEN)


def _fernet() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(_SECRET.encode()).digest()))


# ---------------------------------------------------------------- persistence

async def _fetch() -> dict | None:
    """Saved state, {} if none exists yet, None if it could not be read."""
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as c:
            r = await c.get(bucket_url(STATE_PATH), headers=auth_headers())
    except httpx.HTTPError:
        return None
    if r.status_code == 404:
        return {}
    if r.status_code != 200:
        return None
    return json.loads(_fernet().decrypt(r.content))


async def ensure_loaded() -> bool:
    global _loaded, _load_error, _loop_task, _retry_at
    if not enabled():
        return False
    if _loaded:
        return True
    if time.time() < _retry_at:
        return False
    async with _load_lock:
        if _loaded:
            return True
        _retry_at = time.time() + 60  # don't hammer the bucket (or stall uploads) while it's failing
        try:
            saved = await _fetch()
        except (InvalidToken, ValueError):
            _load_error = "Saved state could not be decrypted - ADMIN_DATA_KEY/ADMIN_TOKEN changed? Saving is paused so it is not overwritten."
            return False
        if saved is None:
            _load_error = "Could not reach the bucket; running in memory only and retrying."
            return False
        _state["log"] = saved.get("log", []) + _state["log"]
        _state["bans"] = {**saved.get("bans", {}), **_state["bans"]}
        _state["gh"] = {**saved.get("gh", {}), **_state["gh"]}
        _state["tokens"] = {**saved.get("tokens", {}), **_state["tokens"]}
        _state["notice"] = saved.get("notice", _state["notice"])
        if "embeds" in saved:
            _state["embeds"] = saved["embeds"]
        _loaded, _load_error, _retry_at = True, "", 0.0
        if _loop_task is None:
            _loop_task = asyncio.create_task(_save_loop())
        return True


async def save() -> bool:
    global _dirty
    if not (enabled() and _loaded):
        return False
    async with _save_lock:
        _dirty = False
        _state["log"] = _state["log"][-MAX_LOG_ROWS:]
        blob = _fernet().encrypt(json.dumps(_state).encode())
        try:
            await asyncio.to_thread(_do_upload_bytes, blob, STATE_PATH)
            return True
        except Exception:
            _dirty = True
            return False


async def _save_loop() -> None:
    while True:
        await asyncio.sleep(SAVE_INTERVAL)
        if _dirty:
            await save()


# ------------------------------------------------------------------ recording

def _row(ip: str, name: str, path: str, size: int, method: str, ua: str = "", status: str = "ok", extra: str = "") -> None:
    global _dirty
    _state["log"].append({
        "id": uuid.uuid4().hex[:8], "t": int(time.time()), "ip": ip, "name": (name or "")[:200],
        "path": path, "size": size, "method": method, "ua": (ua or "")[:200], "status": status, "extra": extra[:100],
    })
    _dirty = True


async def record_upload(ctx, path: str) -> None:
    if await ensure_loaded():
        _row(ctx.ip, ctx.filename, path, ctx.size, ctx.method, ctx.user_agent, extra=getattr(ctx, "who", ""))
        rec = _state["tokens"].get(getattr(ctx, "token_id", ""))
        if rec:
            rec["last"], rec["uses"] = int(time.time()), rec.get("uses", 0) + 1


async def record_blocked(ctx, reason: str) -> None:
    if await ensure_loaded():
        _row(ctx.ip, ctx.filename, "", ctx.size, ctx.method, ctx.user_agent, status=reason)


async def is_banned(ip: str) -> bool:
    return enabled() and await ensure_loaded() and ip in _state["bans"]


def friends_required() -> bool:
    """Uploads need the owner login or an upload token, but only while the admin dashboard is on."""
    return enabled()


# -------------------------------------------------------------- upload tokens
# A token is "amitcdn_" + 64 random URL-safe characters, shown once when created. Only its SHA-256 is stored, so a leaked
# state blob does not leak working tokens. Holders sign in once (cookie, up to 30 days) or send it as a Bearer header.

FRIEND_COOKIE = "cdn_friend"
TOKEN_ID_LEN = 8


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _find_token(raw: str) -> str | None:
    h = _hash_token(raw)
    found = None
    for tid, rec in _state["tokens"].items():  # no early exit: constant work per attempt
        if hmac.compare_digest(rec.get("hash", ""), h):
            found = tid
    return found


def _token_live(tid: str) -> bool:
    rec = _state["tokens"].get(tid)
    return bool(rec) and (rec["exp"] == 0 or rec["exp"] > time.time())


COOKIE_MAX = 400 * 24 * 3600  # browsers refuse cookies that live longer than this


def _friend_sig(tid: str, did: str, exp: str) -> str:
    return hmac.new(_session_key() + b"friend", f"{tid}.{did}.{exp}".encode(), hashlib.sha256).hexdigest()


def _clean_device(did: str | None) -> str:
    did = (did or "").strip()
    return did if 8 <= len(did) <= 64 and re.fullmatch(r"[A-Za-z0-9_-]+", did) else ""


def _handle(did: str) -> str:
    """Public, non-secret name for a device. The device id itself is never sent back to anyone."""
    return hashlib.sha256(did.encode()).hexdigest()[:10]


def _ua_label(ua: str) -> str:
    """'Chrome on Windows' style name for the list of signed-in devices."""
    ua = ua or ""
    browser = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"),
                                   ("Safari/", "Safari"), ("curl", "curl"), ("python", "Python script")) if k in ua), "Browser")
    system = next((n for k, n in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"),
                                  ("Mac OS", "macOS"), ("Linux", "Linux")) if k in ua), "")
    return f"{browser} on {system}" if system else browser


def device_list(rec: dict, current: str = "") -> list:
    out = [{"handle": _handle(d), "label": v.get("label", "Device"), "since": v["t"], "last": v["last"], "current": d == current}
           for d, v in rec.get("devices", {}).items()]
    return sorted(out, key=lambda x: x["last"], reverse=True)


def _claim_device(rec: dict, did: str, ua: str = "") -> bool:
    """Let this device use the token: known devices always pass, a new one only while a slot is free."""
    global _dirty
    devices = rec.setdefault("devices", {})
    now = int(time.time())
    if did in devices:
        devices[did]["last"] = now
        return True
    if len(devices) >= rec.get("max_devices", 1):
        return False
    devices[did] = {"t": now, "last": now, "label": _ua_label(ua)}
    _dirty = True
    return True


def make_friend_cookie(tid: str, did: str) -> tuple[str, int]:
    """Cookie lasts as long as the token does (browsers cap it near 400 days)."""
    rec = _state["tokens"][tid]
    now = int(time.time())
    exp = rec["exp"] or now + COOKIE_MAX
    return f"{tid}.{did}.{exp}.{_friend_sig(tid, did, str(exp))}", max(min(exp - now, COOKIE_MAX), 1)


async def friend_from_request(request: Request) -> dict | None:
    """The upload-token holder making this request ({"id", "name"}), or None.

    A browser proves itself with the sign-in cookie. A script sends the token as a Bearer header plus an
    X-Device header of its own choosing; either way the device must fit within the token's device limit."""
    if not enabled() or not await ensure_loaded():
        return None
    tid = did = None
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        found = _find_token(auth[7:].strip())
        dev = _clean_device(request.headers.get("x-device"))
        if found and dev and _token_live(found) and _claim_device(_state["tokens"][found], dev, request.headers.get("user-agent", "")):
            tid, did = found, dev
    else:
        parts = (request.cookies.get(FRIEND_COOKIE) or "").split(".")
        if len(parts) == 4:
            tid_c, did_c, exp, sig = parts
            if exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, _friend_sig(tid_c, did_c, exp)) \
                    and _same_origin(request):
                rec = _state["tokens"].get(tid_c)
                if rec and did_c in rec.get("devices", {}):  # a reset or revoke kills the cookie at once
                    tid, did = tid_c, did_c
    if tid and _token_live(tid):
        return {"id": tid, "name": _state["tokens"][tid]["name"], "device": did}
    return None


# --------------------------------------------------------------- owner session

SESSION_COOKIE = "cdn_session"
SESSION_TTL = 30 * 24 * 3600


def _session_key() -> bytes:
    # Includes ADMIN_TOKEN, so rotating the token signs every session out.
    return hashlib.sha256(f"session|{ADMIN_TOKEN}|{_SECRET}".encode()).digest()


def make_session() -> str:
    exp = str(int(time.time()) + SESSION_TTL)
    return f"{exp}.{hmac.new(_session_key(), exp.encode(), hashlib.sha256).hexdigest()}"


def _valid_session(value: str | None) -> bool:
    if not value or not enabled():
        return False
    exp, _, sig = value.partition(".")
    if not exp.isdigit() or int(exp) < time.time():
        return False
    good = hmac.new(_session_key(), exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good)


def _same_origin(request: Request) -> bool:
    """Cookie-authenticated writes must come from our own pages (CSRF guard on top of SameSite=Lax)."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return True
    site = request.headers.get("sec-fetch-site")
    if site:
        return site in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin:
        host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
        return urlparse(origin).netloc == host
    return False


def is_owner(request: Request) -> bool:
    """True for a request carrying a valid owner session cookie (and, for writes, from our own site)."""
    return _valid_session(request.cookies.get(SESSION_COOKIE)) and _same_origin(request)


def _is_https(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip() == "https"


# ------------------------------------------------------- GitHub sync allowlist

def _gh_key(owner: str, owner_id: str) -> str:
    return owner_id or owner.lower()


async def gh_check(owner: str, owner_id: str) -> None:
    """Raise unless this GitHub account may sync. A new account is listed for approval and refused."""
    global _dirty
    if not enabled() or owner.lower() in GH_ALWAYS_ALLOW and not await ensure_loaded():
        return
    if not await ensure_loaded():  # can't see the allowlist: refuse rather than let anyone in
        raise HTTPException(status_code=503, detail="The allowlist can't be read right now. Try again shortly.")
    key = _gh_key(owner, owner_id)
    rec = _state["gh"].get(key)
    if rec and rec["status"] == "banned":
        raise HTTPException(status_code=403, detail="This GitHub account is banned from the CDN.")
    if owner.lower() in GH_ALWAYS_ALLOW or (rec and rec["status"] == "allowed"):
        return
    if not rec:
        now = int(time.time())
        _state["gh"][key] = {"status": "pending", "first": now, "last": now, "syncs": 0, "repos": [],
                             "owner": owner, "owner_id": owner_id}
        _dirty = True
        await save()  # so it shows up for approval even after a restart
    raise HTTPException(
        status_code=403,
        detail=f"'{owner}' needs approval from the CDN owner before syncing. The request has been recorded.",
    )


async def gh_record(owner: str, owner_id: str, repo: str, actor: str, ip: str, size: int, dest: str) -> None:
    global _dirty
    if not await ensure_loaded():
        return
    now = int(time.time())
    key = _gh_key(owner, owner_id)
    status = "allowed" if owner.lower() in GH_ALWAYS_ALLOW else "pending"
    rec = _state["gh"].setdefault(key, {"status": status, "first": now, "syncs": 0, "repos": []})
    rec.update(owner=owner, owner_id=owner_id, last=now, last_ip=ip, last_actor=actor)
    rec["syncs"] += 1
    if repo not in rec["repos"]:
        rec["repos"] = (rec["repos"] + [repo])[-20:]
    _row(ip, f"{owner}/{repo}", dest, size, "github", status="ok", extra=f"actor {actor}")
    _dirty = True
    if rec["syncs"] == 1:
        await save()  # new account: persist right away so it shows up for approval


# ------------------------------------------------------------------ file manager

RAW_BASE = os.getenv("RAW_BASE_URL") or f"https://{os.getenv('RAW_DOMAIN', 'raw.cdn.amit.is-a.dev')}"


def _clean(path: str, root_ok: bool = False) -> str:
    """A safe bucket path. Internal `_...` folders are never reachable from the file manager."""
    path = (path or "").strip().strip("/")
    if not path and root_ok:
        return ""
    parts = path.split("/")
    if "\\" in path or any(p in ("", ".", "..") for p in parts) or parts[0].startswith("_"):
        raise HTTPException(status_code=400, detail="Invalid or protected path.")
    return path


def _items(path: str, recursive: bool = False) -> list:
    storage._ensure_bucket()
    return list(storage.api.list_bucket_tree(storage.HF_BUCKET_ID, prefix=path or None, recursive=recursive))


def _exists(path: str) -> bool:
    return bool(storage.files_under(path))


def _write(**ops) -> None:
    storage.api.batch_bucket_files(storage.HF_BUCKET_ID, **ops)
    storage._cache.clear()


class MoveBody(BaseModel):
    src: str
    dst: str


@router.get("/api/admin/files")
async def admin_files(request: Request, path: str = ""):
    _require_admin(request)
    path = _clean(path, root_ok=True)
    out = []
    for it in await asyncio.to_thread(_items, path):
        name = it.path.rsplit("/", 1)[-1]
        if name == ".keep" or it.path.startswith("_") or (path and not it.path.startswith(path + "/")):
            continue
        is_dir = not hasattr(it, "size")
        out.append({"name": name, "path": it.path, "dir": is_dir, "size": 0 if is_dir else it.size})
    out.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    return {"path": path, "items": out, "raw_base": RAW_BASE.rstrip("/")}


@router.post("/api/admin/files/upload")
async def admin_files_upload(request: Request, file: UploadFile = File(...), folder: str = Form(""),
                             keep_name: bool = Form(True)):
    _require_admin(request)
    folder = _clean(folder, root_ok=True)
    name = storage.sanitize_filename(file.filename)
    if not keep_name:
        name = f"{str(uuid.uuid4())[:8]}-{name}"
    dest = _clean(f"{folder}/{name}" if folder else name)
    if await asyncio.to_thread(_exists, dest):
        raise HTTPException(status_code=409, detail=f"{dest} already exists.")
    with tempfile.NamedTemporaryFile() as tmp:
        await asyncio.to_thread(shutil.copyfileobj, file.file, tmp)
        tmp.flush()
        await asyncio.to_thread(_write, add=[(tmp.name, dest)])
    return {"ok": True, "path": dest, "raw_url": f"{RAW_BASE.rstrip('/')}/{dest}"}


@router.post("/api/admin/files/mkdir")
async def admin_files_mkdir(request: Request, body: PathBody):
    _require_admin(request)
    path = _clean(body.path)
    if await asyncio.to_thread(_exists, path):
        raise HTTPException(status_code=409, detail=f"{path} already exists.")
    await asyncio.to_thread(_write, add=[(b"\n", f"{path}/.keep")])
    return {"ok": True}


def _move(src: str, dst: str) -> int:
    files = [it for it in _items(src, recursive=True)
             if hasattr(it, "size") and (it.path == src or it.path.startswith(src + "/"))]
    if not files:
        raise HTTPException(status_code=404, detail=f"Nothing found at {src}")
    if _exists(dst):
        raise HTTPException(status_code=409, detail=f"{dst} already exists.")
    # Copy first (server-side, by hash), delete only once every copy has succeeded.
    _write(copy=[("bucket", storage.HF_BUCKET_ID, f.xet_hash, dst + f.path[len(src):]) for f in files])
    _write(delete=[f.path for f in files])
    return len(files)


@router.post("/api/admin/files/move")
async def admin_files_move(request: Request, body: MoveBody):
    _require_admin(request)
    src, dst = _clean(body.src), _clean(body.dst)
    if dst == src or dst.startswith(src + "/"):
        raise HTTPException(status_code=400, detail="Can't move something into itself.")
    return {"ok": True, "moved": await asyncio.to_thread(_move, src, dst)}


@router.post("/api/admin/files/delete")
async def admin_files_delete(request: Request, body: PathBody):
    _require_admin(request)
    await asyncio.to_thread(storage.delete_object, _clean(body.path))
    return {"ok": True}


# ------------------------------------------------------------------ dashboard

def _require_admin(request: Request) -> None:
    """The dashboard API is for the signed-in owner only (GitHub sign-in sets the session cookie)."""
    if not enabled():
        raise HTTPException(status_code=404, detail="Not found")
    if not is_owner(request):
        raise HTTPException(status_code=401, detail="Sign in with GitHub.")


_GH_STATE_COOKIE = "cdn_gh_state"
_GH_NEXT_COOKIE = "cdn_gh_next"
LOGIN_NEXT = ("/new", "/shorten", "/admin")  # where signing in may send someone


def login_next(value: str, default: str = "/new") -> str:
    return value if value in LOGIN_NEXT or value.startswith("/admin/") and value[7:] in _SECTIONS else default


def _base_url(request: Request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return f"{'https' if _is_https(request) else 'http'}://{host}"


def _login_error(request: Request, msg: str) -> RedirectResponse:
    resp = RedirectResponse("/login?next=/admin&e=" + quote(msg), status_code=302)
    resp.delete_cookie(_GH_STATE_COOKIE, path="/api/admin/github")
    return resp


@router.get("/api/admin/github/login")
async def admin_github_login(request: Request, next: str = ""):
    if not enabled() or not GITHUB_LOGIN_ON:
        raise HTTPException(status_code=404, detail="Not found")
    state = secrets.token_urlsafe(24)
    url = "https://github.com/login/oauth/authorize?" + urlencode({
        "client_id": GITHUB_CLIENT_ID,
        "redirect_uri": _base_url(request) + "/api/admin/github/callback",
        "state": state,
    })
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(_GH_STATE_COOKIE, state, max_age=600, httponly=True, secure=_is_https(request),
                    samesite="lax", path="/api/admin/github")
    resp.set_cookie(_GH_NEXT_COOKIE, login_next(next, "/admin"), max_age=600, httponly=True, secure=_is_https(request),
                    samesite="lax", path="/api/admin/github")
    return resp


@router.get("/api/admin/github/callback")
async def admin_github_callback(request: Request, code: str = "", state: str = ""):
    if not enabled() or not GITHUB_LOGIN_ON:
        raise HTTPException(status_code=404, detail="Not found")
    saved = request.cookies.get(_GH_STATE_COOKIE, "")
    if not state or not saved or not hmac.compare_digest(state.encode(), saved.encode()):
        return _login_error(request, "Login expired. Try again.")
    if not code:
        return _login_error(request, "GitHub login was cancelled.")
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            tr = await c.post("https://github.com/login/oauth/access_token",
                              headers={"Accept": "application/json"},
                              json={"client_id": GITHUB_CLIENT_ID, "client_secret": GITHUB_CLIENT_SECRET, "code": code,
                                    "redirect_uri": _base_url(request) + "/api/admin/github/callback"})
            access = (tr.json() or {}).get("access_token")
            if not access:
                return _login_error(request, "GitHub login failed.")
            ur = await c.get("https://api.github.com/user",
                             headers={"Authorization": f"Bearer {access}", "Accept": "application/vnd.github+json"})
            uid = str((ur.json() or {}).get("id", "")) if ur.status_code == 200 else ""
    except Exception:
        return _login_error(request, "Could not reach GitHub. Try again.")
    if not uid or not hmac.compare_digest(uid.encode(), ADMIN_GITHUB_ID.encode()):
        return _login_error(request, "This GitHub account is not allowed.")
    resp = RedirectResponse(login_next(request.cookies.get(_GH_NEXT_COOKIE, ""), "/admin"), status_code=302)
    resp.set_cookie(SESSION_COOKIE, make_session(), max_age=SESSION_TTL, httponly=True,
                    secure=_is_https(request), samesite="lax", path="/")
    resp.delete_cookie(_GH_STATE_COOKIE, path="/api/admin/github")
    return resp


@router.post("/api/admin/logout")
async def admin_logout():
    resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@router.get("/api/admin/me")
async def admin_me(request: Request):
    friend = None if is_owner(request) else await friend_from_request(request)
    body = {"owner": is_owner(request), "friend": friend["name"] if friend else None}
    if not enabled():
        body["open"] = True  # no dashboard, so no tokens: the pages show everything
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


class FriendLoginBody(BaseModel):
    token: str
    device: str = ""  # random id the browser keeps in localStorage, so signing in again reuses its slot
    remove: str = ""  # handle of another signed-in device to sign out first, to free its slot


@router.post("/api/friend/login")
async def friend_login(request: Request, body: FriendLoginBody):
    if not enabled() or not await ensure_loaded():
        raise HTTPException(status_code=404, detail="Not found")
    from .upload_guard import get_client_ip  # lazy: upload_guard imports this module
    ip = get_client_ip(request)
    now = time.time()
    fails = _auth_fails.setdefault(ip, deque())
    while fails and now - fails[0] > 60:
        fails.popleft()
    if len(fails) >= 8:
        raise HTTPException(status_code=429, detail="Too many attempts. Wait a minute.")
    tid = _find_token(body.token.strip())
    if not tid or not _token_live(tid):
        fails.append(now)
        raise HTTPException(status_code=401, detail="That token is wrong, expired or was revoked.")
    did = _clean_device(body.device)
    if not did:
        raise HTTPException(status_code=400, detail="Missing device id. Reload the page and try again.")
    rec = _state["tokens"][tid]
    if body.remove:  # holding the token is enough to sign other devices out of it
        for d in [d for d in rec.get("devices", {}) if _handle(d) == body.remove and d != did]:
            rec["devices"].pop(d)
    if not _claim_device(rec, did, request.headers.get("user-agent", "")):
        n = rec.get("max_devices", 1)
        return JSONResponse(
            {"detail": f"This token is signed in on {n} of {n} allowed device{'s' if n != 1 else ''}. "
                       "Sign one out to use this device.",
             "devices": device_list(rec), "max": n},
            status_code=409, headers={"Cache-Control": "no-store"})
    await _mutate_and_save()
    value, max_age = make_friend_cookie(tid, did)
    resp = JSONResponse({"ok": True, "name": _state["tokens"][tid]["name"]}, headers={"Cache-Control": "no-store"})
    resp.set_cookie(FRIEND_COOKIE, value, max_age=max_age, httponly=True, secure=_is_https(request),
                    samesite="lax", path="/")
    return resp


@router.get("/api/friend/devices")
async def friend_devices(request: Request):
    friend = await friend_from_request(request)
    if not friend:
        raise HTTPException(status_code=401, detail="Not signed in with an upload token.")
    rec = _state["tokens"][friend["id"]]
    return JSONResponse({"devices": device_list(rec, friend["device"]), "max": rec.get("max_devices", 1)},
                        headers={"Cache-Control": "no-store"})


class DeviceRemoveBody(BaseModel):
    handle: str


@router.post("/api/friend/devices/remove")
async def friend_device_remove(request: Request, body: DeviceRemoveBody):
    """Sign one of the token's devices out (this one included)."""
    friend = await friend_from_request(request)
    if not friend:
        raise HTTPException(status_code=401, detail="Not signed in with an upload token.")
    rec = _state["tokens"][friend["id"]]
    gone = [d for d in rec.get("devices", {}) if _handle(d) == body.handle]
    for d in gone:
        rec["devices"].pop(d)
    if not gone:
        raise HTTPException(status_code=404, detail="No such device.")
    return await _mutate_and_save()


@router.post("/api/friend/logout")
async def friend_logout():
    resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    resp.delete_cookie(FRIEND_COOKIE, path="/")
    return resp


class IpBody(BaseModel):
    ip: str
    note: str = ""


class GhBody(BaseModel):
    key: str
    action: str  # allow | revoke | ban


class PathBody(BaseModel):
    path: str


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    if not enabled():
        raise HTTPException(status_code=404, detail="Not found")
    if not is_owner(request):  # one sign-in page for everyone
        return RedirectResponse("/login?next=" + login_next(request.url.path, "/admin"), status_code=303,
                                headers={"Cache-Control": "no-store"})
    page = _PAGE
    if not GITHUB_LOGIN_ON:
        page = page.replace(_GH_BUTTON, '<p class="bad">GitHub sign-in is not set up on this server (GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET).</p>', 1)
    page = page.replace('<html lang="en">', '<html lang="en" class="in">', 1)  # signed in: never paint the old form
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


_SECTIONS = {"overview", "bandwidth", "files", "uploads", "tokens", "bans", "accounts", "notice", "embeds", "server"}


class NoticeBody(BaseModel):
    text: str = ""
    link: str = ""


@router.get("/api/notice")
async def public_notice():
    if enabled():
        await ensure_loaded()
    return JSONResponse(_state["notice"], headers={"Cache-Control": "no-store"})


@router.post("/api/admin/notice")
async def admin_notice(request: Request, body: NoticeBody):
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    text, link = body.text.strip(), body.link.strip()
    if len(text) > 300:
        raise HTTPException(status_code=400, detail="Keep the notice under 300 characters.")
    local = link.startswith("/") and not link.startswith("//")
    if link and not (local or link.startswith("https://")):
        raise HTTPException(status_code=400, detail="The link must start with / or https://")
    # a new id makes the bar reappear for people who had closed the previous one
    _state["notice"] = {"id": int(time.time() * 1000), "on": bool(text), "text": text, "link": link}
    return await _mutate_and_save()


@router.get("/admin/{section}", response_class=HTMLResponse)
async def admin_section(request: Request, section: str):
    """Each dashboard section has its own address; the page itself reads the path and shows that section."""
    if section not in _SECTIONS:
        raise HTTPException(status_code=404, detail="Not found")
    return await admin_page(request)


def _search(q: str) -> list:
    """Case-insensitive search over file name, CDN path, IP, GitHub repo/actor, method and status.
    Every word must match. A pasted CDN link works too (only its path is used)."""
    q = (q or "").strip()
    if q.lower().startswith(("http://", "https://")):
        q = unquote(urlparse(q).path).strip("/")
    terms = q.lower().split()
    if not terms:
        return _state["log"]
    out = []
    for r in _state["log"]:
        hay = " ".join((r["name"], r["path"], r["ip"], r["method"], r["status"], r.get("extra", ""))).lower()
        if all(t in hay for t in terms):
            out.append(r)
    return out


@router.get("/api/admin/state")
async def admin_state(request: Request, q: str = ""):
    _require_admin(request)
    await ensure_loaded()
    from .upload_guard import get_client_ip, is_cloudflare_ip, is_public_ip, TRUST_CF_CONNECTING_IP, TRUSTED_PROXY_HOPS
    h = request.headers
    me = get_client_ip(request)
    rows = _search(q)
    return {
        "whoami": {
            "detected": me, "ok": is_public_ip(me) and not is_cloudflare_ip(me),
            "x_forwarded_for": h.get("x-forwarded-for"), "cf_connecting_ip": h.get("cf-connecting-ip"),
            "true_client_ip": h.get("true-client-ip"), "socket_peer": request.client.host if request.client else None,
            "trust_cf_header": TRUST_CF_CONNECTING_IP, "proxy_hops": TRUSTED_PROXY_HOPS,
        },
        "now": int(time.time()), "error": _load_error,
        "log": rows[-300:][::-1], "matched": len(rows), "total": len(_state["log"]),
        "blocked": sum(1 for r in _state["log"] if r["status"] not in ("ok", "deleted")), "bans": _state["bans"],
        "tokens": sorted(((k, {**{x: v for x, v in t.items() if x not in ("hash", "devices")},
                               "ndev": len(t.get("devices", {})), "max_devices": t.get("max_devices", 1)})
                          for k, t in _state["tokens"].items()),
                         key=lambda kv: kv[1]["created"], reverse=True),
        "gh": sorted(_state["gh"].items(), key=lambda kv: kv[1].get("last", 0), reverse=True),
        "always_allow": sorted(GH_ALWAYS_ALLOW),
    }


async def _mutate_and_save() -> dict:
    if not await save():
        raise HTTPException(status_code=503, detail=_load_error or "Could not save to the bucket - try again.")
    return {"ok": True}


@router.post("/api/admin/ban")
async def admin_ban(request: Request, body: IpBody):
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    try:
        ip = str(ipaddress.ip_address(body.ip.strip()))
    except ValueError:  # also stops "unknown" (undetectable IP) from banning everyone
        raise HTTPException(status_code=400, detail="Not a valid IP address.")
    from .upload_guard import is_cloudflare_ip, get_client_ip
    if ip == get_client_ip(request):
        raise HTTPException(status_code=400, detail="That is your own IP address. Banning it would lock you out.")
    if not ipaddress.ip_address(ip).is_global or is_cloudflare_ip(ip):
        raise HTTPException(
            status_code=400,
            detail="That is an internal or Cloudflare address, not a real visitor (banning it could block many people). The server is not seeing visitor IPs correctly - see 'How the server sees you' at the top of the dashboard.",
        )
    _state["bans"][ip] = {"t": int(time.time()), "note": body.note[:100]}
    return await _mutate_and_save()


@router.post("/api/admin/unban")
async def admin_unban(request: Request, body: IpBody):
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    _state["bans"].pop(body.ip.strip(), None)
    return await _mutate_and_save()


class TokenCreateBody(BaseModel):
    name: str
    days: int = 0  # 0 = never expires
    devices: int = 1  # how many devices may sign in with it


class TokenRevokeBody(BaseModel):
    id: str


@router.post("/api/admin/token/create")
async def admin_token_create(request: Request, body: TokenCreateBody):
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    name = body.name.strip()[:50]
    if not name:
        raise HTTPException(status_code=400, detail="Give the token a name (who it is for).")
    if not 0 <= body.days <= 3650:
        raise HTTPException(status_code=400, detail="Days must be 0 (never expires) to 3650.")
    if not 1 <= body.devices <= 100:
        raise HTTPException(status_code=400, detail="Devices must be between 1 and 100.")
    raw = "amitcdn_" + secrets.token_urlsafe(48)  # prefix + 64 random characters
    tid = uuid.uuid4().hex[:TOKEN_ID_LEN]
    now = int(time.time())
    _state["tokens"][tid] = {"name": name, "hash": _hash_token(raw), "created": now,
                             "exp": now + body.days * 86400 if body.days else 0, "last": 0, "uses": 0,
                             "max_devices": body.devices, "devices": {}}
    await _mutate_and_save()
    return {"ok": True, "id": tid, "token": raw}


@router.post("/api/admin/token/reset")
async def admin_token_reset(request: Request, body: TokenRevokeBody):
    """Forget every device that signed in with this token; they all have to sign in again (new slots)."""
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    rec = _state["tokens"].get(body.id.strip())
    if not rec:
        raise HTTPException(status_code=404, detail="No such token.")
    rec["devices"] = {}
    return await _mutate_and_save()


@router.post("/api/admin/token/revoke")
async def admin_token_revoke(request: Request, body: TokenRevokeBody):
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    _state["tokens"].pop(body.id.strip(), None)
    return await _mutate_and_save()


@router.post("/api/admin/gh")
async def admin_gh(request: Request, body: GhBody):
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    rec = _state["gh"].get(body.key)
    if not rec or body.action not in {"allow", "revoke", "ban"}:
        raise HTTPException(status_code=400, detail="Unknown account or action.")
    rec["status"] = {"allow": "allowed", "revoke": "pending", "ban": "banned"}[body.action]
    return await _mutate_and_save()


class LinkBody(BaseModel):
    link: str


class LinkDeleteBody(BaseModel):
    link: str
    confirm_path: str


def _resolve_link(link: str) -> str:
    """A CDN page link, raw link, /api/get or /api/pack link, or a plain path -> the bucket path it points at."""
    s = (link or "").strip()
    if not s or len(s) > 2000:
        raise HTTPException(status_code=400, detail="Paste a link to a file or folder.")
    path = urlparse(s).path if "://" in s else s.split("?")[0].split("#")[0]
    path = unquote(path).strip()
    for prefix in ("/api/get/", "/api/pack/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    path = path.strip("/")
    parts = path.split("/")
    if len(parts) < 2 or any(p in ("", ".", "..") for p in parts) or path.startswith("_"):
        raise HTTPException(status_code=400, detail="Not a deletable path. Use a file, or a folder at least two levels deep (like owner/repo).")
    return path


@router.post("/api/admin/delete-link/preview")
async def admin_delete_link_preview(request: Request, body: LinkBody):
    _require_admin(request)
    path = _resolve_link(body.link)
    files = await asyncio.to_thread(storage.files_under, path)
    if not files:
        raise HTTPException(status_code=404, detail=f"Nothing found at {path}")
    total = sum(sz for _, sz in files)
    return {
        "path": path,
        "kind": "file" if len(files) == 1 and files[0][0] == path else "folder",
        "count": len(files),
        "size": total,
        "sample": [p for p, _ in files[:8]],
    }


@router.post("/api/admin/delete-link")
async def admin_delete_link(request: Request, body: LinkDeleteBody):
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    path = _resolve_link(body.link)
    if path != body.confirm_path.strip().strip("/"):
        raise HTTPException(status_code=400, detail="That link no longer matches what was checked. Check it again.")
    files = await asyncio.to_thread(storage.files_under, path)
    if not files:
        raise HTTPException(status_code=404, detail=f"Nothing found at {path}")
    await asyncio.to_thread(storage.delete_object, path)
    for r in _state["log"]:
        if r["path"] == path or r["path"].startswith(path + "/"):
            r["status"] = "deleted"
    await _mutate_and_save()
    return {"ok": True, "deleted": len(files), "path": path}


@router.post("/api/admin/delete")
async def admin_delete(request: Request, body: PathBody):
    _require_admin(request)
    if not await ensure_loaded():
        raise HTTPException(status_code=503, detail=_load_error)
    path = body.path.strip().strip("/")
    parts = path.split("/")
    if len(parts) < 2 or ".." in parts or path.startswith("_"):
        raise HTTPException(status_code=400, detail="Invalid path.")
    await asyncio.to_thread(storage.delete_object, path)
    for r in _state["log"]:
        if r["path"] == path:
            r["status"] = "deleted"
    return await _mutate_and_save()
_GH_BUTTON = '<button class="primary" id="ghbtn" onclick="location.href=\'/api/admin/github/login\'">Sign in with GitHub</button>'

_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex"><title>CDN admin</title>
<style>
html.in #login{display:none}
#boot{display:none;width:28px;height:28px;margin:30vh auto 0;border:3px solid var(--border);border-top-color:var(--accent);border-radius:50%;animation:spin .8s linear infinite}
html.in #boot{display:block}
@keyframes spin{to{transform:rotate(360deg)}}
@media(prefers-reduced-motion:reduce){#boot{animation-duration:2.4s}}
@font-face{font-family:"Plex Sans";font-weight:400;font-display:swap;src:url("/static/fonts/plex-sans-400.woff2") format("woff2")}
@font-face{font-family:"Plex Sans";font-weight:600;font-display:swap;src:url("/static/fonts/plex-sans-600.woff2") format("woff2")}
@font-face{font-family:"Plex Sans";font-weight:700;font-display:swap;src:url("/static/fonts/plex-sans-700.woff2") format("woff2")}
@font-face{font-family:"Plex Mono";font-weight:400;font-display:swap;src:url("/static/fonts/plex-mono-400.woff2") format("woff2")}
@font-face{font-family:"Plex Mono";font-weight:600;font-display:swap;src:url("/static/fonts/plex-mono-600.woff2") format("woff2")}
@font-face{font-family:"Noto Sans";font-weight:100 900;font-display:swap;src:url("/static/fonts/noto-sans-latin.woff2") format("woff2")}
/*TOKENS*/
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{font:14px/1.45 var(--font);margin:0 auto;padding:14px 14px 64px;background:var(--bg);color:var(--text);max-width:1200px;-webkit-text-size-adjust:100%}
header.bar .home{display:flex;align-items:center;gap:10px;color:inherit;text-decoration:none}header.bar .home img{display:block;border-radius:4px}header.bar{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px}
h1{font-size:18px;margin:0}h2{font-size:14px;margin:20px 0 8px;color:var(--muted);font-weight:600;scroll-margin-top:54px}
a{color:var(--accent);text-decoration:none}
.links{display:flex;gap:8px;align-items:center}
.tiles{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-bottom:12px}
.tile{display:block;background:var(--surface);border:1px solid var(--border);border-radius:var(--r);padding:8px 12px;color:var(--text);text-decoration:none}
.tile b{display:block;font-size:20px;line-height:1.2}.tile span{font-size:11px;color:var(--muted)}.tile.amb{border-color:var(--warning)}.tile.amb b{color:var(--warning)}

/* Sticky Mobile Quick Nav */
.jump-bar{position:sticky;top:0;z-index:20;background:var(--bg);padding:6px 0 8px;display:flex;gap:6px;overflow-x:auto;-webkit-overflow-scrolling:touch;scrollbar-width:none;border-bottom:1px solid var(--surface-2);margin-bottom:8px}
.jump-bar::-webkit-scrollbar{display:none}
.jump-bar a{white-space:nowrap;font-size:12px;background:var(--surface);border:1px solid var(--border);padding:4px 10px;border-radius:var(--r);color:var(--text)}
.jump-bar a.has-badge{border-color:var(--warning);color:var(--warning)}

/* Standard Horizontal Scroll Table Layout */
.table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch;border:1px solid var(--border);border-radius:var(--r);background:var(--surface);margin-bottom:10px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--surface-2);vertical-align:middle}
tr:last-child td{border-bottom:0}
th{color:var(--muted);font-weight:600}
.act{white-space:nowrap;text-align:right}.name{overflow-wrap:anywhere}
button{font:inherit;font-size:12px;min-height:28px;padding:3px 8px;border-radius:var(--r);border:1px solid var(--border);background:var(--bg);color:var(--text);cursor:pointer}
button.red{border-color:var(--danger-border);color:var(--danger)}button.green{border-color:var(--success);color:var(--success)}button:active{background:var(--surface-2)}
input{font:inherit;font-size:14px;padding:8px 10px;border-radius:var(--r);border:1px solid var(--border);background:var(--bg);color:var(--text);width:100%;max-width:420px}
.mono{font-family:var(--mono);font-size:12px;overflow-wrap:break-word}.nw{white-space:nowrap}
.dim{color:var(--muted)}.bad{color:var(--danger)}.ok{color:var(--success)}.warn{color:var(--warning)}
.badge{display:inline-block;padding:1px 5px;border-radius:var(--r);font-size:10px;font-weight:600;text-transform:uppercase}
.badge.ok{background:var(--success-soft);color:var(--success)}.badge.bad{background:var(--danger-soft);color:var(--danger)}.badge.dim{background:var(--surface-2);color:var(--muted)}.badge.warn{background:var(--warning-soft);color:var(--warning)}
.banner{background:var(--danger-soft);border:1px solid var(--danger-border);padding:8px 12px;border-radius:var(--r);margin:10px 0;font-size:13px}

/* Collapsible sections */
details.box{margin-bottom:10px;scroll-margin-top:54px}
details.box summary{cursor:pointer;font-weight:600;font-size:13px;color:var(--text);display:flex;align-items:center;justify-content:space-between;list-style:none;padding:4px 0}
details.box summary::-webkit-details-marker{display:none}
details.box summary::after{content:'+';font-size:14px;color:var(--muted)}
details.box[open] summary::after{content:'−'}
details.box .content{margin-top:6px}
.who p{margin:6px 0 0;font-size:12px}

#login{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:20px}#login input{flex:1 1 220px}
#qrow,#dlrow{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px}#qrow input,#dlrow input{flex:1 1 240px}
#qinfo{font-size:12px}

@media(min-width:721px){
  .tiles{grid-template-columns:repeat(4,1fr)}
  .jump-bar{display:none}
  details.box summary{display:none}
  details.box .content{margin-top:0}
}
@media(max-width:720px){
  body{padding:10px 10px 64px}
  /* Stagit-style strict single line horizontal scrolling on mobile */
  th,td{white-space:nowrap}
  .name,.mono{overflow-wrap:normal}
}
.shell{display:flex;gap:16px;align-items:flex-start}.side{display:flex;flex-direction:column;gap:4px;width:130px;flex:none;position:sticky;top:10px}
.side button{text-align:left;font-size:13px;padding:7px 10px}.side button.on{background:var(--accent-soft);border-color:var(--accent);color:var(--accent)}
.main{flex:1;min-width:0}.tab{display:none}.tab.on{display:block}
#fbar{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px}#crumbs{flex:1 1 200px;overflow-wrap:anywhere}
#fm{border:1px solid var(--border);border-radius:var(--r);background:var(--surface);min-height:160px}#fm.drag{border:2px dashed var(--accent)}
.f{display:flex;gap:10px;align-items:center;padding:7px 10px;border-bottom:1px solid var(--surface-2)}
.f .n{flex:1;min-width:0;overflow-wrap:anywhere;cursor:pointer}.f .ic{width:32px;height:32px;flex:none;display:grid;place-items:center;font-size:20px;object-fit:cover;border-radius:4px}
.f .a{display:flex;gap:4px;flex-wrap:wrap;justify-content:flex-end}
#fm.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;padding:8px;align-content:start}
.grid .f{flex-direction:column;border:1px solid var(--border);border-radius:var(--r);text-align:center}.grid .f .ic{width:100%;height:90px;font-size:44px}.grid .f .a{justify-content:center}
dialog{background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:var(--r);max-width:min(900px,94vw)}
dialog img,dialog video{max-width:100%;max-height:75vh}dialog iframe{width:80vw;max-width:860px;height:75vh;border:0;background:#fff}
@media(max-width:720px){#fm:not(.grid) .f{flex-wrap:wrap}#fm:not(.grid) .a{width:100%}.shell{display:block}.side{flex-direction:row;width:auto;position:static;margin-bottom:10px}.jump-bar{display:none}}
/* busy indicators */
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);z-index:80;width:max-content;max-width:90vw;display:flex;align-items:center;gap:10px;padding:12px 16px;background:var(--surface-2);color:var(--text);border:1px solid var(--border-strong);border-left:4px solid var(--accent);font-size:14px;overflow-wrap:anywhere}
#toast.err{border-left-color:var(--danger)}#toast.wait::before{content:'';flex:none;width:14px;height:14px;border:2px solid var(--accent);border-top-color:transparent;border-radius:50%;animation:spin .8s linear infinite}
.fl{display:flex;flex-direction:column;gap:4px;font:11px var(--mono);text-transform:uppercase;letter-spacing:.08em;color:var(--muted)}
#busy{display:none;position:fixed;top:0;left:0;right:0;height:3px;z-index:50;overflow:hidden;background:var(--surface-2)}#busy.on{display:block}
#busy::after{content:'';position:absolute;top:0;bottom:0;width:40%;background:var(--accent);animation:slide 1s ease-in-out infinite}
@keyframes slide{from{left:-40%}to{left:100%}}
button.loading{opacity:.7;pointer-events:none}button.loading::after{content:'';display:inline-block;width:10px;height:10px;margin-left:8px;border:2px solid currentColor;border-top-color:transparent;border-radius:50%;animation:spin .8s linear infinite;vertical-align:-1px}
#fmsg progress{display:block;width:100%;height:6px;margin:4px 0 8px;accent-color:var(--accent)}
/* dashboard skin */
#site-notice{margin:-14px -14px 12px}@media(max-width:720px){#site-notice{margin:-10px -10px 10px}}
@media(max-width:720px){
  html #app .side{display:flex;flex-direction:column;flex-wrap:nowrap;position:fixed;top:0;bottom:0;left:0;width:230px;max-width:80vw;z-index:70;margin:0;padding:14px 0;background:var(--surface);border:0;border-right:1px solid var(--border);overflow-y:auto;transform:translateX(-100%);visibility:hidden;transition:transform .2s,visibility .2s}
  html body.menu-open #app .side{transform:none;visibility:visible;box-shadow:0 0 0 100vmax var(--scrim)}
  html #app .side button{flex:none;width:100%;text-align:left;font-size:13px;padding:13px 18px;border:0;border-left:2px solid transparent}
  html #app .side button.on{border-left-color:var(--accent)}
  html body #menu{display:block!important}
  html:not(.in) body:has(#app[style*="none"]) #menu{display:none!important}
}
.bar{border-bottom:1px solid var(--border);padding-bottom:12px}
h1,h2,th,.tile span,.side button,.jump-bar a{font-family:var(--mono);text-transform:uppercase;letter-spacing:.08em}
h1{font-size:14px}h2,th{font-size:11px;font-weight:400}
.tiles{gap:0;border:1px solid var(--border);border-width:1px 0 0 1px}
.tile{border-width:0 1px 1px 0;padding:14px}.tile b{font-size:28px;font-weight:600;margin-bottom:4px}.tile span{font-size:10px}
th{background:var(--surface-2)}th,td{padding:11px 12px}
button{min-height:34px;padding:5px 12px;background:transparent}
.primary{background:var(--accent-solid);color:var(--accent-contrast);border-color:var(--accent-solid)}button.primary:active{background:var(--accent-solid-hover)}
.side{width:170px;border-right:1px solid var(--border);padding-right:12px;min-height:60vh}
.side button{border:0;border-left:2px solid transparent;font-size:12px;padding:10px 12px}.side button.on{border-left-color:var(--accent)}
input:not([type=checkbox]){border-radius:var(--r);appearance:none;-webkit-appearance:none}input:focus{outline:0;border-color:var(--accent)}
select{font:inherit;font-size:14px;padding:8px 32px 8px 10px;border-radius:var(--r);border:1px solid var(--border);background-color:var(--bg);color:var(--text);cursor:pointer;appearance:none;-webkit-appearance:none;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23888' stroke-width='3' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right 10px center}
select:focus{outline:0;border-color:var(--accent)}
select option{background:var(--bg);color:var(--text)}
input[type=search]::-webkit-search-cancel-button{-webkit-appearance:none}
input[type=checkbox]{appearance:none;-webkit-appearance:none;width:18px!important;height:18px;padding:0;margin:0;flex:none;vertical-align:middle;border:1px solid var(--border-strong)}
input[type=checkbox]:checked{background:var(--accent);border-color:var(--accent);box-shadow:inset 0 0 0 3px var(--bg)}
.f .ic{border-radius:0}
#login{display:flex;flex-direction:column;align-items:stretch;gap:12px;max-width:400px;margin:10vh auto 0;padding:28px 24px 24px;border:1px solid var(--border);border-top:3px solid var(--accent);border-radius:var(--r);background:var(--surface);box-shadow:0 12px 40px rgba(0,0,0,.35)}
#login img{width:44px;height:44px;border-radius:6px}#login h2{margin:6px 0 0;font:700 26px var(--font);letter-spacing:-.01em;text-transform:none;color:var(--text)}
#login p{margin:0 0 6px;color:var(--muted)}#login p.sub{margin:-6px 0 6px}
#login .onlyowner{display:flex;gap:10px;align-items:flex-start;padding:11px 12px;border:1px solid var(--warning-border,var(--warning));background:var(--warning-soft);color:var(--text);border-radius:var(--r);font-size:13px;line-height:1.5}
#login .onlyowner svg{flex:none;margin-top:2px;color:var(--warning)}#login .onlyowner b{display:block;margin-bottom:2px;color:var(--warning);font-size:13px;letter-spacing:.02em;text-transform:uppercase}#login .onlyowner a{text-decoration:underline;text-underline-offset:3px}
#login input{flex:none;max-width:none;min-height:46px;padding:0 12px;border-radius:var(--r)}#login input:focus{outline:2px solid var(--accent);outline-offset:1px}
#login button{min-height:46px;font-size:15px;font-weight:600;border-radius:var(--r);cursor:pointer}#login button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
#login #lerr:not(:empty){padding:9px 11px;border:1px solid var(--danger-border,var(--danger));background:var(--danger-soft);border-radius:var(--r);font-size:13px}
#loginfoot{margin:48px auto 0;max-width:600px;text-align:center;color:var(--muted);font-size:13px}#login[style*="none"]~#loginfoot,html.in #loginfoot{display:none}
#loginfoot .art{width:min(100%,600px);margin:0 auto 18px}#loginfoot nav{display:flex;flex-wrap:wrap;justify-content:center;gap:6px 20px}#loginfoot a{color:var(--muted)}#loginfoot a:hover{color:var(--accent)}
#loginfoot p{margin:14px 0 0;line-height:1.7}#loginfoot p a{color:var(--text);text-decoration:underline;text-decoration-color:var(--border-strong);text-underline-offset:3px}
#ask{width:min(420px,92vw);padding:20px}#ask::backdrop,#pv::backdrop{background:var(--scrim)}
#ask p{margin:0 0 14px;white-space:pre-wrap;overflow-wrap:anywhere}#ask input{max-width:none;margin-bottom:14px}#ask div{display:flex;justify-content:flex-end;gap:8px}
#ask .danger{background:var(--danger);border-color:var(--danger);color:var(--on-solid)}
@media(max-width:720px){.side{border:0;border-bottom:1px solid var(--border);padding:0;min-height:0}.side button{flex:1;text-align:center;border-left:0;border-bottom:2px solid transparent}.side button.on{border-bottom-color:var(--accent)}.side{flex-wrap:wrap;width:100%;box-sizing:border-box;gap:0}.side button{flex:1 1 22%;min-width:0;padding:11px 2px;font-size:11px;letter-spacing:.04em;white-space:nowrap;border-bottom:2px solid var(--border)}.side button.on{border-bottom-color:var(--accent)}}
@media(max-width:720px){
.cards{border:0;background:none;overflow:visible}.cards table,.cards tbody,.cards tr,.cards td{display:block}
.cards tr:first-child{display:none}.cards tr{border:1px solid var(--border);background:var(--surface);margin-bottom:10px}
.cards td{white-space:normal;text-align:left;padding:5px 12px;border:0;overflow-wrap:anywhere}
.cards td[data-l]{display:flex;justify-content:space-between;gap:12px}.cards td[data-l]::before{content:attr(data-l);color:var(--muted);font:11px var(--mono);text-transform:uppercase;letter-spacing:.08em}
.cards td.name{padding:10px 12px;background:var(--surface-2);font-weight:600}.cards td.act{padding:8px 12px}
.cards td.empty{padding:14px 12px}}
</style></head><body>
<header class="bar"><button id="menu" aria-label="Menu" aria-controls="sidenav" aria-expanded="false" style="display:none">&#9776;</button><a class="home" href="/" aria-label="Back to the CDN homepage" title="Back to homepage"><img src="/static/icons/logo.svg" alt="" width="28" height="28"><h1>CDN admin</h1></a><div class="links" id="nav" style="display:none"><a href="/stats">Stats</a><button onclick="logout()">Log out</button></div></header>
<script src="/static/notice.js" defer></script>
<div id="busy" role="progressbar" aria-label="Working"></div>
<div id="boot" role="status" aria-label="Loading"></div>
<div id="login"><img src="/static/icons/logo.svg" alt=""><h2>Sign in</h2><p class="sub">Manage files, uploads and access.</p><div class="onlyowner" role="note"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg><div><b>Owner only</b>This page is private. Only the site owner can sign in, and every other account, including other GitHub users, is refused. Have an upload token? Use it on the <a href="/new">Upload page</a>, not here.</div></div><button class="primary" id="ghbtn" onclick="location.href='/api/admin/github/login'">Sign in with GitHub</button><span id="lerr" class="bad" role="alert"></span></div>
<footer id="loginfoot"><div class="art"><script src="https://raw.cdn.amit.is-a.dev/assets/signature.js" data-color="var(--muted)"></script></div><nav aria-label="Footer"><a href="/documentation">Docs</a><a href="/new">Upload</a><a href="/history">History</a><a href="/stats">Stats</a><a href="/terms">Terms</a><a href="/privacy">Privacy</a><a href="https://github.com/notamitgamer/cdnV2">GitHub</a></nav><p>&copy; 2026 <a href="https://github.com/notamitgamer">notamitgamer</a> &middot; <a href="https://github.com/notamitgamer/cdnV2/blob/main/LICENSE">MIT License</a><br>nothing here is a permanent fixture.__COMMIT__</p></footer>
<dialog id="ask"></dialog>
<div id="app" style="display:none">
<div class="shell"><nav class="side" id="sidenav"><button data-tab="overview">Overview</button><button data-tab="bandwidth">Bandwidth</button><button data-tab="files">Files</button><button data-tab="uploads">Uploads</button><button data-tab="tokens">Tokens</button><button data-tab="bans">Bans</button><button data-tab="accounts">Accounts</button><button data-tab="notice">Notice</button><button data-tab="embeds">Embeds</button><button data-tab="server">Server</button></nav>
<div class="main"><div class="tab" id="t-overview"><div id="ov"></div></div>
<div class="tab" id="t-bandwidth"><div id="bw"></div></div>
<div class="tab" id="t-files"><div id="fbar"><div id="crumbs"></div><label class="dim"><input id="keep" type="checkbox" checked style="width:auto"> keep names</label>
<span id="selbar" hidden><b id="seln"></b> <button data-f="msel">Move</button> <button class="red" data-f="dsel">Delete</button> <button data-f="csel">Clear</button></span><button data-f="all">Select all</button><button data-f="new">New folder</button><button data-f="up" class="primary">Upload</button><button data-f="view">Grid / list</button><input id="pick" type="file" multiple hidden></div>
<div id="fmsg" class="dim"></div><div id="fm"></div><dialog id="pv"></dialog></div>
<div class="tab" id="t-uploads">
<h2 id="dellink-h" style="margin-top:0">Delete by link</h2>
<div id="dellink"><div id="dlrow"><input id="dl" type="text" placeholder="Paste a file or folder link" autocomplete="off" spellcheck="false"><button onclick="dlCheck()">Check</button></div><div id="dlout" style="margin:8px 0 14px"></div></div>
<h2 id="uploads-h" style="margin-top:0">Recent uploads</h2>
<div id="qrow"><input id="q" type="search" placeholder="Search file name, link, IP, status..." autocomplete="off"><span id="qinfo" class="dim"></span></div>
<div id="uploads"></div></div>
<div class="tab" id="t-tokens"><div id="tk"></div></div>
<div class="tab" id="t-bans"><div id="bn"></div></div>
<div class="tab" id="t-accounts"><div id="ac"></div></div>
<div class="tab" id="t-notice"><div style="display:flex;flex-direction:column;gap:10px;max-width:520px">
<label class="fl">Announcement text<textarea id="ntext" rows="3" maxlength="300" style="font:14px var(--font);padding:8px 10px;background:var(--bg);color:var(--text);border:1px solid var(--border)"></textarea></label>
<label class="fl">"Know more" link (optional)<input id="nlink" type="text" placeholder="/notice or https://..."></label>
<p class="dim" style="margin:0;font-size:12px">Clear the text and save to remove the notice.</p>
<div><button class="primary" onclick="saveNotice()">Save notice</button> <span id="nmsg" class="dim" role="status"></span></div></div></div>
<div class="tab" id="t-embeds"><div id="em" style="display:flex;flex-direction:column;gap:12px;max-width:520px"></div></div>
<div class="tab" id="t-server"><div id="sv"></div></div>
</div></div></div>
<script>
// In-page replacement for confirm(), prompt() and alert().
// Resolves to null on cancel, the typed text for prompts, otherwise true.
function ask(msg,o={}){
  const d=document.getElementById('ask'),has=o.value!==undefined;
  d.innerHTML='<form method="dialog"><p></p>'+(has?'<input aria-label="Value">':'')+'<div>'+(o.info?'':'<button type="button" value="no">Cancel</button>')+'<button value="ok"></button></div></form>';
  d.querySelector('p').textContent=msg;
  const ok=d.querySelector('[value=ok]'),i=d.querySelector('input'),no=d.querySelector('[value=no]');
  ok.textContent=o.ok||'OK';ok.className=o.danger?'danger':'primary';
  if(i)i.value=o.value;
  if(no)no.onclick=()=>d.close('no');
  d.returnValue='';d.showModal();if(i)i.select();
  return new Promise(res=>d.addEventListener('close',()=>res(d.returnValue==='ok'?(i?i.value:true):null),{once:true}));
}
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt=t=>new Date(t*1000).toLocaleString([],{dateStyle:'short',timeStyle:'short'}),nf=n=>Number(n).toLocaleString();
const sz=n=>n>=1048576?(n/1048576).toFixed(1)+' MB':n>=1024?(n/1024).toFixed(1)+' KB':n+' B';
let timer=null,Q='',qt=null;
{const e=new URLSearchParams(location.search).get('e');if(e){document.getElementById('lerr').textContent=e;history.replaceState(null,'','/admin')}}
// Every request except the 20s background refresh shows the top bar and spins the button that started it.
let PENDING=0,CLICKED=null;
document.addEventListener('click',e=>{const b=e.target.closest('button');CLICKED=b;setTimeout(()=>{if(CLICKED===b)CLICKED=null},0)},true);
function busy(){
  const b=CLICKED;PENDING++;document.getElementById('busy').classList.add('on');if(b)b.classList.add('loading');
  return()=>{if(!--PENDING)document.getElementById('busy').classList.remove('on');if(b)b.classList.remove('loading')};
}
async function api(p,body,quiet){
  const done=quiet?null:busy();
  try{
  const r=await fetch(p,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
  if(r.status===401){location.href='/login?next=/admin';throw new Error('Signed out')}
  let j;try{j=await r.json()}catch(e){throw new Error('The server hit an error ('+r.status+'). Try again in a moment.')}
  if(!r.ok)throw new Error(j.detail||'Request failed ('+r.status+')');return j;
  }finally{if(done)done()}
}
const btn=(label,cls,path,body,ask)=>`<button class="${cls}" data-p="${esc(path)}" data-b="${esc(JSON.stringify(body))}" data-ask="${esc(ask||'')}">${esc(label)}</button>`;

const TABS=['overview','bandwidth','files','uploads','tokens','bans','accounts','notice','embeds','server'];
function menu(open){document.body.classList.toggle('menu-open',open);document.getElementById('menu').setAttribute('aria-expanded',open)}
document.getElementById('menu').addEventListener('click',()=>menu(!document.body.classList.contains('menu-open')));
document.addEventListener('click',e=>{if(!e.target.closest('#sidenav,#menu'))menu(false)});
document.addEventListener('keydown',e=>{if(e.key==='Escape')menu(false)});
let NLOADED=false;
function fillNotice(){if(NLOADED)return;api('/api/notice',undefined,true).then(n=>{NLOADED=true;document.getElementById('ntext').value=n.text;document.getElementById('nlink').value=n.link;if(!n.on)document.getElementById('ntext').value=''}).catch(()=>{})}
async function loadBandwidth(){
  try{
    const r=await api('/api/admin/bandwidth',undefined,true);
    const pct=(n,d)=>d?Math.round(n/d*100):0,warn=(n,d)=>d&&n>=d*.7?'amb':'';
    const tile=(n,l,c)=>`<div class="tile ${c}"><b>${n}</b><span>${l}</span></div>`;
    const rows=(list,head)=>`<div class="table-wrap"><table><tr><th>${head}</th><th>Sent</th></tr>`+(list.map(([k,v])=>`<tr><td class="name mono">${esc(k)}</td><td class="nw">${sz(v)}</td></tr>`).join('')||empty(2,'Nothing yet.'))+'</table></div>';
    let h=`<div class="tiles">${tile(sz(r.today),'today',warn(r.today,r.cap))}${tile(pct(r.today,r.cap)+'%','of daily cap',warn(r.today,r.cap))}${tile(sz(r.month),'this month',warn(r.month,r.quota))}${tile(pct(r.month,r.quota)+'%','of monthly quota',warn(r.month,r.quota))}</div>`;
    if(r.cap&&r.today>=r.cap)h+='<div class="banner">Daily cap reached: downloads are paused for everyone but you until 00:00 UTC.</div>';
    else if(r.month>=r.quota*.7)h+='<div class="banner">Over 70% of the monthly quota is used.</div>';
    if(!r.saved)h+='<div class="banner">Saved totals could not be read; these counts are since the last restart.</div>';
    h+='<h2>Top files this month</h2>'+rows(r.top,'File')+'<h2>Last 14 days (UTC)</h2>'+rows(r.days,'Day');
    document.getElementById('bw').innerHTML=h;
  }catch(e){document.getElementById('bw').textContent=e.message}
}
async function saveNotice(){
  const m=document.getElementById('nmsg');m.textContent='';
  try{await api('/api/admin/notice',{text:document.getElementById('ntext').value,link:document.getElementById('nlink').value});m.textContent=document.getElementById('ntext').value.trim()?'Saved':'Notice removed';try{localStorage.removeItem('notice-dismissed')}catch(e){}window.dispatchEvent(new Event('notice-changed'))}
  catch(err){ask(err.message,{info:true})}
}
let EM=null;
async function loadEmbeds(){try{EM=await api('/api/admin/embeds',undefined,true);drawEmbeds()}catch(e){document.getElementById('em').textContent=e.message}}
function drawEmbeds(){
  const row=(label,key,on)=>`<label style="display:flex;gap:10px;align-items:center"><input type="checkbox" data-em="${esc(key)}"${on?' checked':''}><span>${esc(label)}</span></label>`;
  document.getElementById('em').innerHTML=row('Protect files from embedding on other sites','on',EM.on)+row('Allow Discord, Slack and similar previews of files','previews',EM.previews)
    +'<h2>Default domains</h2>'+EM.defaults.map(d=>row(d,'d:'+d,!EM.off.includes(d))).join('')
    +'<h2>Added domains</h2>'+(EM.added.map((d,i)=>`<div style="display:flex;justify-content:space-between;gap:10px;align-items:center"><span class="mono">${esc(d)}</span><button class="red" data-emrm="${i}">Remove</button></div>`).join('')||'<span class="dim">None yet.</span>')
    +'<div style="display:flex;gap:8px"><input id="emnew" type="text" placeholder="example.com or *.example.com" autocomplete="off" spellcheck="false" style="flex:1"><button class="primary" id="emadd">Add</button></div><p class="dim" style="margin:0;font-size:12px">Changes save at once. This CDN itself is always allowed.</p>';
}
let EMSAVING=false;
function toast(msg,kind){
  let t=document.getElementById('toast');
  if(!t){t=document.createElement('div');t.id='toast';t.setAttribute('role','status');document.body.appendChild(t)}
  clearTimeout(t._h);t.className=kind||'';t.textContent=msg;
  if(kind!=='wait')t._h=setTimeout(()=>t.remove(),kind==='err'?6000:2500);
}
async function saveEmbeds(next,done){
  if(EMSAVING)return;
  EMSAVING=true;toast('Saving... stay on this page','wait');
  document.querySelectorAll('#em input,#em button').forEach(x=>x.disabled=true);
  try{await api('/api/admin/embeds',next);toast(done,'ok')}catch(e){toast('Not saved: '+e.message,'err')}
  EMSAVING=false;await loadEmbeds();
}
addEventListener('beforeunload',e=>{if(EMSAVING){e.preventDefault();e.returnValue=''}});
document.getElementById('em').addEventListener('change',e=>{
  const k=e.target.dataset.em;if(!k)return;const n={...EM};
  if(k.startsWith('d:'))n.off=e.target.checked?EM.off.filter(d=>d!==k.slice(2)):[...EM.off,k.slice(2)];else n[k]=e.target.checked;
  const what=k.startsWith('d:')?k.slice(2):k==='on'?'Embed protection':'Chat previews';
  saveEmbeds(n,what+(e.target.checked?' turned on':' turned off'));
});
document.getElementById('em').addEventListener('click',e=>{
  const rm=e.target.closest('[data-emrm]'),v=document.getElementById('emnew');
  if(rm)saveEmbeds({...EM,added:EM.added.filter((_,i)=>i!=rm.dataset.emrm)},EM.added[rm.dataset.emrm]+' removed');
  else if(e.target.closest('#emadd')&&v.value.trim())saveEmbeds({...EM,added:[...EM.added,v.value]},v.value.trim()+' added');
});
function tabFromPath(){const m=location.pathname.replace(/\\/+$/,'').split('/')[2];return TABS.includes(m)?m:'overview'}
function showTab(name,push){
  if(!TABS.includes(name))name='overview';
  document.querySelectorAll('#sidenav [data-tab]').forEach(b=>b.classList.toggle('on',b.dataset.tab===name));
  document.querySelectorAll('.tab').forEach(s=>s.classList.toggle('on',s.id==='t-'+name));
  const url=name==='overview'?'/admin':'/admin/'+name;
  if(push&&location.pathname!==url)history.pushState({tab:name},'',url);
  document.title='CDN admin - '+name[0].toUpperCase()+name.slice(1);
  if(push)window.scrollTo(0,0);
  menu(false);if(name==='notice')fillNotice();if(name==='bandwidth')loadBandwidth();if(name==='embeds')loadEmbeds();
}
window.addEventListener('popstate',()=>showTab(tabFromPath(),false));
showTab(tabFromPath(),false);
document.addEventListener('click',async e=>{
  const b=e.target.closest('button[data-p]');if(!b)return;
  if(b.dataset.ask&&!await ask(b.dataset.ask,{ok:b.textContent,danger:b.classList.contains('red')}))return;
  try{await api(b.dataset.p,JSON.parse(b.dataset.b));load()}catch(err){ask(err.message,{info:true})}
});

const svg=d=>`<svg width="55%" height="55%" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">${d}</svg>`;
const DIR_ICON=svg('<path d="M22 21H2V3h7l2 3h11z"/>'),FILE_ICON=svg('<path d="M14.5 2H4v20h16V7.5zM14 2v6h6"/>');
let FP='',FI=[],RAW='',GRID=false;
const SEL=new Set();
function selbar(){document.getElementById('selbar').hidden=!SEL.size;document.getElementById('seln').textContent=SEL.size+' selected'}
document.addEventListener('change',e=>{const c=e.target.closest('[data-s]');if(!c)return;const p=FI[c.dataset.s].path;c.checked?SEL.add(p):SEL.delete(p);selbar()});
async function bulk(kind){
  let to='';
  if(kind==='move'){to=await ask('Move selected into folder (empty = root)',{value:FP,ok:'Move'});if(to===null)return;to=to.trim().replace(/^\\/+|\\/+$/g,'')}
  else if(!await ask(`Permanently delete ${SEL.size} selected item(s), including everything inside folders?`,{ok:'Delete',danger:true}))return;
  const errs=[];let n=0;const list=[...SEL];
  for(const p of list){
    $('fmsg').textContent=`${kind==='move'?'Moving':'Deleting'} ${++n}/${list.length}...`;
    const dst=(to?to+'/':'')+p.split('/').pop();
    if(kind==='move'&&dst===p)continue;
    try{await api('/api/admin/files/'+kind,kind==='move'?{src:p,dst}:{path:p});SEL.delete(p)}catch(e){errs.push(p+': '+e.message)}
  }
  await files();if(errs.length)ask(errs.join('\\n'),{info:true});
}
const $=i=>document.getElementById(i),enc=p=>p.split('/').map(encodeURIComponent).join('/');
async function files(p){
  if(p!==undefined&&p!==FP){FP=p;SEL.clear()}
  try{const r=await api('/api/admin/files?path='+encodeURIComponent(FP));FI=r.items;RAW=r.raw_base;draw()}catch(e){$('fmsg').textContent=e.message}
}
function draw(){
  let acc='';
  for(const p of [...SEL])if(!FI.some(x=>x.path===p))SEL.delete(p);
  selbar();
  $('crumbs').innerHTML='<a href="#" data-f="go" data-d="">root</a>'+FP.split('/').filter(Boolean).map(s=>{acc+=(acc?'/':'')+s;return ` / <a href="#" data-f="go" data-d="${esc(acc)}">${esc(s)}</a>`}).join('');
  const b=(f,l,i,c='')=>`<button class="${c}" data-f="${f}" data-i="${i}">${l}</button>`;
  $('fm').className=GRID?'grid':'';
  $('fm').innerHTML=FI.map((x,i)=>{
    const img=!x.dir&&/\\.(png|jpe?g|gif|webp|avif|svg)$/i.test(x.name);
    const ic=img?`<img class="ic" loading="lazy" alt="" src="${esc(/\\.svg$/i.test(x.name)?RAW+'/'+enc(x.path):'/api/thumb/'+enc(x.path))}">`:`<span class="ic">${x.dir?DIR_ICON:FILE_ICON}</span>`;
    return `<div class="f"><input type="checkbox" data-s="${i}" aria-label="Select" style="width:auto;flex:none"${SEL.has(x.path)?' checked':''}>${ic}<span class="n" data-f="open" data-i="${i}">${esc(x.name)}${x.dir?'':` <span class="dim">${sz(x.size)}</span>`}</span><span class="a">`
      +(x.dir?'':b('link','Link',i)+b('raw','Raw',i))+b('move','Rename / move',i)+b('del','Delete',i,'red')+'</span></div>';
  }).join('')||'<p class="dim" style="padding:10px">Empty. Drop files here.</p>';
  if(FI.some(x=>x.dir)&&FP.split('/').length===1&&FP)$('fmsg').textContent='Note: if this is a GitHub-synced folder, the next sync overwrites manual changes.';
  else $('fmsg').textContent='';
}
async function send(list){
  let n=0;const errs=[];
  for(const f of list){
    $('fmsg').textContent=`Uploading ${++n}/${list.length}: ${f.name}`;
    const d=new FormData();d.append('file',f);d.append('folder',FP);d.append('keep_name',$('keep').checked);
    const label=$('fmsg').textContent,done=busy();
    try{await new Promise((ok,fail)=>{
      const x=new XMLHttpRequest();x.open('POST','/api/admin/files/upload');
      x.upload.onprogress=ev=>{if(!ev.lengthComputable)return;const pc=Math.round(ev.loaded/ev.total*100);$('fmsg').innerHTML=esc(label)+(pc<100?' - '+pc+'%<progress max="100" value="'+pc+'"></progress>':' - saving...<progress></progress>')};
      x.onload=()=>{if(x.status<300)return ok();let m='Upload failed ('+x.status+')';try{m=JSON.parse(x.responseText).detail||m}catch(e){}fail(new Error(m))};
      x.onerror=()=>fail(new Error('Network error'));x.send(d);
    })}catch(e){errs.push(f.name+': '+e.message)}finally{done()}
  }
  await files();if(errs.length)ask(errs.join('\\n'),{info:true});
}
function preview(x){
  const u=esc(RAW+'/'+enc(x.path)),n=x.name.toLowerCase();
  const m=/\\.(png|jpe?g|gif|webp|avif|svg)$/.test(n)?`<img src="${u}">`:/\\.(mp4|webm)$/.test(n)?`<video src="${u}" controls></video>`:/\\.(mp3|wav|ogg|m4a)$/.test(n)?`<audio src="${u}" controls></audio>`:/\\.(pdf|txt|md|json|csv|py|c|cpp|js|css)$/.test(n)?`<iframe sandbox src="${u}"></iframe>`:'<p class="dim">No preview.</p>';
  $('pv').innerHTML=`<p class="mono">${esc(x.path)}</p>${m}<p><a href="/${esc(enc(x.path))}" target="_blank" rel="noopener">Open page</a> <button data-f="close">Close</button></p>`;$('pv').showModal();
}
document.addEventListener('click',async e=>{
  const t=e.target.closest('[data-tab]');
  if(t){if(e.metaKey||e.ctrlKey||e.shiftKey||e.button)return;e.preventDefault();showTab(t.dataset.tab,true);return}
  const b=e.target.closest('[data-f]');if(!b)return;e.preventDefault();
  const f=b.dataset.f,x=FI[b.dataset.i];
  try{
    if(f==='go')return files(b.dataset.d);
    if(f==='all'){FI.forEach(i=>SEL.add(i.path));return draw()}
    if(f==='csel'){SEL.clear();return draw()}
    if(f==='msel')return await bulk('move');
    if(f==='dsel')return await bulk('delete');
    if(f==='view'){GRID=!GRID;return draw()}
    if(f==='up')return $('pick').click();
    if(f==='close'){$('pv').close();$('pv').innerHTML='';return}
    if(f==='open')return x.dir?files(x.path):preview(x);
    if(f==='link'||f==='raw'){await navigator.clipboard.writeText((f==='raw'?RAW:location.origin)+'/'+enc(x.path));b.textContent='Copied';return}
    if(f==='new'){const n=await ask('New folder name',{value:'',ok:'Create'});if(!n)return;await api('/api/admin/files/mkdir',{path:(FP?FP+'/':'')+n})}
    if(f==='move'){const d=await ask('New path (old links will stop working)',{value:x.path,ok:'Move'});if(!d||d===x.path)return;$('fmsg').textContent='Moving...';await api('/api/admin/files/move',{src:x.path,dst:d})}
    if(f==='del'){if(!await ask(`Permanently delete ${x.path}${x.dir?' and everything in it':''}?`,{ok:'Delete',danger:true}))return;await api('/api/admin/files/delete',{path:x.path})}
    await files();
  }catch(err){ask(err.message,{info:true});files()}
});
$('pick').addEventListener('change',e=>{send([...e.target.files]).then(()=>e.target.value='')});
for(const ev of ['dragover','dragleave','drop'])$('fm').addEventListener(ev,e=>{e.preventDefault();$('fm').classList.toggle('drag',ev==='dragover');if(ev==='drop')send([...e.dataTransfer.files])});
async function load(first,quiet){
  try{
    const s=await api('/api/admin/state?q='+encodeURIComponent(Q),undefined,quiet);
    document.getElementById('boot').style.display='none';
    document.getElementById('login').style.display='none';document.getElementById('app').style.display='block';document.getElementById('nav').style.display='flex';
    render(s);if(first)files();if(tabFromPath()==='bandwidth')loadBandwidth();if(!timer)timer=setInterval(()=>load(false,true),20000);
  }catch(e){
    if(first){document.getElementById('lerr').textContent=e.message}
    if(timer){clearInterval(timer);timer=null}
    document.getElementById('boot').style.display='none';
    document.getElementById('login').style.display='flex';document.getElementById('app').style.display='none';document.getElementById('nav').style.display='none';
  }
}
let DL=null;
async function dlCheck(){
  const out=document.getElementById('dlout'),v=document.getElementById('dl').value.trim();DL=null;
  if(!v){out.textContent='';return}
  out.innerHTML='<span class="dim">Checking...</span>';
  try{
    const r=await api('/api/admin/delete-link/preview',{link:v});DL=r;
    out.innerHTML=`<div><b>${r.kind==='folder'?'Folder':'File'}</b> <span class="mono name">${esc(r.path)}</span> - ${nf(r.count)} file${r.count===1?'':'s'}, ${sz(r.size)}</div>`
      +(r.kind==='folder'?`<div class="dim" style="font-size:12px;margin:4px 0">${r.sample.map(esc).join('<br>')}${r.count>r.sample.length?`<br>...and ${nf(r.count-r.sample.length)} more`:''}</div>`:'')
      +`<button class="red" style="margin-top:6px" onclick="dlDelete()">Delete ${nf(r.count)} file${r.count===1?'':'s'}</button>`;
  }catch(e){out.innerHTML=`<span class="bad">${esc(e.message)}</span>`}
}
async function dlDelete(){
  if(!DL||!await ask(`Permanently delete ${DL.count} file${DL.count===1?'':'s'} under ${DL.path}?`,{ok:'Delete',danger:true}))return;
  const out=document.getElementById('dlout'),v=document.getElementById('dl').value.trim();
  try{
    const r=await api('/api/admin/delete-link',{link:v,confirm_path:DL.path});DL=null;
    document.getElementById('dl').value='';out.innerHTML=`<span class="ok">Deleted ${nf(r.deleted)} file${r.deleted===1?'':'s'} from ${esc(r.path)}</span>`;load();
  }catch(e){out.innerHTML=`<span class="bad">${esc(e.message)}</span>`}
}
document.addEventListener('keydown',e=>{if(e.key==='Enter'&&e.target.id==='dl')dlCheck()});
const GH='/api/admin/gh';
let NEWTOK=null;
async function createToken(){
  const name=document.getElementById('tname').value.trim();let d=document.getElementById('tdays').value;
  if(d==='c')d=document.getElementById('tcustom').value;
  if(!name){ask('Give the token a name first (who it is for).',{info:true});return}
  try{const r=await api('/api/admin/token/create',{name,days:parseInt(d,10)||0,devices:parseInt(document.getElementById('tdev').value,10)||1});NEWTOK={name,token:r.token};load()}catch(err){ask(err.message,{info:true})}
}
function copyTok(){navigator.clipboard.writeText(NEWTOK.token).then(()=>{document.getElementById('tcopy').textContent='Copied'}).catch(()=>{document.getElementById('tnewv').select()})}
function doneTok(){NEWTOK=null;load()}
function tdaysChange(){document.getElementById('tcustom').style.display=document.getElementById('tdays').value==='c'?'':'none'}
const empty=(n,t)=>`<tr><td class="empty dim" colspan="${n}">${t}</td></tr>`;
function logout(){fetch('/api/admin/logout',{method:'POST'}).catch(()=>{}).then(()=>{location.href='/login'});if(timer){clearInterval(timer);timer=null}document.getElementById('app').style.display='none';document.getElementById('nav').style.display='none';document.getElementById('login').style.display='flex'}

function render(s){
  const me=(s.whoami||{}).detected,banned=s.bans,toks=s.tokens||[],nfr=toks.length,nb=Object.keys(banned).length,pend=s.gh.filter(([k,g])=>g.status==='pending');
  
  const tile=(n,l,c,href,tab)=>`<${href?`a href="${href}"${tab?` data-tab="${tab}"`:''}`:'div'} class="tile ${c||''}"><b>${n}</b><span>${l}</span></${href?'a':'div'}>`;
  let t=`<div class="tiles">${tile(nf(s.total),'uploads saved')}${tile(nf(s.blocked),'blocked attempts',s.blocked?'amb':'')}${tile(nb,'banned IPs','','/admin/bans','bans')}${tile(pend.length,'awaiting approval',pend.length?'amb':'','/admin/accounts','accounts')}</div>`;
  if(s.error)t+=`<div class="banner">${esc(s.error)}</div>`;
  
  t+=`<details id="pending" class="box" ${pend.length?'open':''}>
    <summary>Waiting for approval (${pend.length})</summary><div class="content">`;
  if(pend.length){
    t+='<div class="table-wrap"><table><tr><th>GitHub account</th><th>Repos</th><th>Syncs</th><th>Last sync</th><th></th></tr>';
    for(const [k,g] of pend)t+=`<tr><td><a href="https://github.com/${encodeURIComponent(g.owner)}" target="_blank" rel="noopener" class="name">${esc(g.owner)}</a></td><td>${esc((g.repos||[]).join(', '))}</td><td>${g.syncs}</td><td>${fmt(g.last)}</td><td class="act">${btn('Allow','green',GH,{key:k,action:'allow'})} ${btn('Ban','red',GH,{key:k,action:'ban'},'Ban this GitHub account?')}</td></tr>`;
    t+='</table></div>';
  }else t+='<p class="dim" style="margin:2px 0">Nothing waiting. A new GitHub account shows up here when it first tries to sync.</p>';
  t+='</div></details>';
  const ovHtml=t;t='';

  const nowS=s.now;
  t+=`<details id="tokens" class="box" open><summary>Upload tokens (${nfr})</summary><div class="content"><p class="dim" style="margin:2px 0 8px">Give a friend a token and they paste it on the Upload page to upload to <b>uploads</b> and <b>third-party</b>. They stay signed in until the token expires, on as many devices as you allow (default 1). Nobody else can upload. You, signed in, can upload anywhere.</p>`;
  t+=`<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px"><label class="fl" style="flex:2;min-width:10rem">Name<input id="tname" type="text" placeholder="Name (who is it for)" aria-label="Token name" maxlength="50"></label><label class="fl">Expires<select id="tdays" aria-label="Expires" onchange="tdaysChange()"><option value="1">1 day</option><option value="7">7 days</option><option value="30" selected>30 days</option><option value="90">90 days</option><option value="0">No expiry</option><option value="c">Custom days...</option></select></label><input id="tcustom" type="number" min="1" max="3650" placeholder="days" aria-label="Custom days" style="display:none;width:6rem"><label class="fl">Device limit<input id="tdev" type="number" min="1" max="100" value="1" aria-label="Devices allowed" title="Devices allowed" style="width:6rem"></label><button class="primary" style="align-self:flex-end;min-height:40px" onclick="createToken()">Create token</button></div>`;
  if(NEWTOK)t+=`<div class="banner" style="background:var(--surface-2);border-color:var(--border-strong)"><b>Token for ${esc(NEWTOK.name)}</b> - copy it now, it is never shown again.<textarea id="tnewv" readonly rows="3" class="mono" style="display:block;width:100%;margin:6px 0;box-sizing:border-box;word-break:break-all;overflow-wrap:anywhere;field-sizing:content;resize:none;padding:8px 10px;background:var(--bg);color:var(--text);border:1px solid var(--border)">${esc(NEWTOK.token)}</textarea><button class="primary" id="tcopy" onclick="copyTok()">Copy token</button> <button onclick="doneTok()">Done</button></div>`;
  t+='<div class="table-wrap"><table><tr><th>Name</th><th>Created</th><th>Expires</th><th>Last used</th><th>Devices</th><th>Uploads</th><th></th></tr>';
  for(const [id,k] of toks){
    const exp=k.exp===0?'<span class="dim">never</span>':k.exp<nowS?'<span class="badge bad">EXPIRED</span>':fmt(k.exp);
    t+=`<tr><td class="name">${esc(k.name)}</td><td>${fmt(k.created)}</td><td>${exp}</td><td>${k.last?fmt(k.last):'<span class="dim">never</span>'}</td><td>${k.ndev}/${k.max_devices}</td><td>${nf(k.uses||0)}</td><td class="act">${btn('Reset devices','','/api/admin/token/reset',{id},'Sign out every device using the token for '+k.name+'? They can sign in again, up to the device limit.')} ${btn('Revoke','red','/api/admin/token/revoke',{id},'Delete the token for '+k.name+'? It stops working immediately.')}</td></tr>`;
  }
  if(!nfr)t+=empty(7,'No tokens yet.');
  t+='</table></div></div></details>';

  const tkHtml=t;t='';
  t+=`<details id="bans" class="box" open><summary>Banned IPs (${nb})</summary><div class="content"><div class="table-wrap"><table><tr><th>IP</th><th>Since</th><th>Note</th><th></th></tr>`;
  for(const ip in banned)t+=`<tr><td class="name mono">${esc(ip)}</td><td>${fmt(banned[ip].t)}</td><td>${esc(banned[ip].note||'')}</td><td class="act">${btn('Unban','','/api/admin/unban',{ip})}</td></tr>`;
  if(!nb)t+=empty(4,'None.');
  t+='</table></div></div></details>';
  const keepIds=['tname','tdays','tcustom','tdev'],keep=keepIds.map(i=>{const e=document.getElementById(i);return e?e.value:''});
  document.getElementById('ov').innerHTML=ovHtml;document.getElementById('tk').innerHTML=tkHtml;document.getElementById('bn').innerHTML=t;
  keepIds.forEach((i,n)=>{const e=document.getElementById(i);if(e&&keep[n])e.value=keep[n]});tdaysChange();

  // Single Line Stagit-Style Table for Uploads
  let u='<div class="table-wrap cards"><table><tr><th>File</th><th>Time</th><th>IP</th><th>Size</th><th>Via</th><th>Status</th><th></th></tr>';
  for(const r of s.log){
    const stBadge=r.status==='ok'?'<span class="badge ok">OK</span>':r.status==='deleted'?'<span class="badge dim">DEL</span>':`<span class="badge bad">${esc(r.status)}</span>`;
    const live=r.path&&r.status==='ok';
    const acts=(r.method==='github'?'':r.ip in banned?'<span class="dim" style="font-size:11px">Banned</span>':r.ip===me?'<span class="dim" style="font-size:11px">Your IP</span>':btn('Ban IP','red','/api/admin/ban',{ip:r.ip},'Ban '+r.ip+'?'))+(live?' '+btn('Delete','red','/api/admin/delete',{path:r.path},'Delete '+r.path+' from the CDN?'):'');
    const nameLink=live?`<a href="/${encodeURI(r.path)}" target="_blank" rel="noopener">${esc(r.name)}</a>`:esc(r.name);
    
    u+=`<tr>
      <td class="name">${nameLink}${r.extra?` <span class="dim" style="font-size:11px">(${esc(r.extra)})</span>`:''}</td>
      <td data-l="Time" class="nw">${fmt(r.t)}</td>
      <td data-l="IP" class="mono">${esc(r.ip)}</td>
      <td data-l="Size" class="nw">${sz(r.size)}</td>
      <td data-l="Via">${esc(r.method)}</td>
      <td data-l="Status">${stBadge}</td>
      <td class="act">${acts}</td>
    </tr>`;
  }
  if(!s.log.length)u+=empty(7,Q?'Nothing matches your search.':'No uploads recorded yet.');
  document.getElementById('uploads').innerHTML=u+'</table></div>';
  document.getElementById('qinfo').textContent=Q?`${s.matched} match${s.matched===1?'':'es'} of ${s.total}`:`${nf(s.total)} saved`;

  let r=`<details id="gh-sec" class="box" open><summary>GitHub accounts (${s.gh.length})</summary><div class="content"><div class="table-wrap"><table><tr><th>Account</th><th>Status</th><th>Repos</th><th>Syncs</th><th>Last IP</th><th>Last sync</th><th></th></tr>`;
  for(const [k,g] of s.gh){
    const c=g.status==='allowed'?'<span class="badge ok">OK</span>':g.status==='banned'?'<span class="badge bad">BANNED</span>':'<span class="badge warn">PENDING</span>';
    r+=`<tr><td class="name">${esc(g.owner)}</td><td>${c}</td><td>${esc((g.repos||[]).join(', '))}</td><td>${g.syncs}</td><td class="mono">${esc(g.last_ip)}</td><td>${fmt(g.last)}</td><td class="act">${g.status!=='allowed'?btn('Allow','green',GH,{key:k,action:'allow'}):btn('Revoke','',GH,{key:k,action:'revoke'})} ${g.status!=='banned'?btn('Ban','red',GH,{key:k,action:'ban'},'Ban this GitHub account?'):''}</td></tr>`;
  }
  if(!s.gh.length)r+=empty(7,'No GitHub syncs yet.');
  r+=`</table></div><p class="dim" style="font-size:12px;margin:8px 0 0">Always allowed: ${esc(s.always_allow.join(', ')||'none')}</p></div></details>`;

  const acHtml=r;r='';
  const w=s.whoami,kv=(a,b)=>`<tr><td>${a}</td><td class="mono">${esc(b==null||b===''?'-':b)}</td></tr>`;
  r+=`<details id="who" class="box who" open><summary>Your IP: <span class="mono ${w.ok?'ok':'bad'}">${esc(w.detected)}</span>${w.ok?'':' <span class="bad">looks wrong</span>'}</summary><div class="content"><div class="table-wrap"><table>${kv('X-Forwarded-For',w.x_forwarded_for)}${kv('CF-Connecting-IP',w.cf_connecting_ip)}${kv('Socket peer',w.socket_peer)}${kv('Settings','TRUST_CF_CONNECTING_IP='+(w.trust_cf_header?1:0)+', TRUSTED_PROXY_HOPS='+w.proxy_hops)}</table></div><p class="dim">Must be your real public IP, or bans will hit the wrong address.</p></div></details>`;
  document.getElementById('ac').innerHTML=acHtml;document.getElementById('sv').innerHTML=r;
}
document.getElementById('q').addEventListener('input',e=>{clearTimeout(qt);qt=setTimeout(()=>{Q=e.target.value.trim();load()},250)});
fetch('/api/admin/me').then(r=>r.json()).then(j=>{if(j.owner)load(true)}).catch(()=>{});
</script></body></html>"""


def _shared_tokens() -> str:
    """The :root token block from app.css, so /admin uses the same palette as the rest of the site."""
    css = (Path(__file__).parent / "static" / "app.css").read_text(encoding="utf-8")
    m = re.search(r"^:root \{.*?^\}", css, re.S | re.M)
    return m.group(0) if m else ""


_PAGE = _PAGE.replace("/*TOKENS*/", _shared_tokens())
_SHA = os.getenv("RENDER_GIT_COMMIT", "").strip()
_PAGE = _PAGE.replace("__COMMIT__", (f'<br>running commit <a href="https://github.com/notamitgamer/cdnV2/commit/{_SHA}">{_SHA[:7]}</a>' if re.fullmatch(r"[0-9a-f]{7,40}", _SHA) else ""))
