"""Offline checks for who may upload (owner login, upload tokens) and for HTML on the raw domain.

Run from the repo root:  python tests/test_access.py
"""

import json
import os
import sys
import time

os.environ.setdefault("HF_BUCKET_ID", "ci/placeholder")
os.environ["ADMIN_TOKEN"] = "test-token"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app import admin, upload_guard  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok  -", msg)


# --- stubs: no bucket, no network ------------------------------------------------------------------
async def fake_loaded():
    return True


async def fake_save():
    return {"ok": True}


async def fake_upload(temp_path, filename, folder="uploads"):
    return f"{folder}/ab12cd34-{filename}"


admin.ensure_loaded = fake_loaded
admin._mutate_and_save = fake_save
m.upload_temp_file = fake_upload
upload_guard.VPN_BLOCK = False

HOME = {"Origin": "http://testserver"}  # what a browser sends from our own pages
EVIL = {"Origin": "https://evil.example"}


def put(client, folder="uploads", name="a.txt", headers=None):
    return client.put if False else client.post(
        "/api/put", files={"files": (name, b"hello")}, data={"folder": folder}, headers=headers or {})


# --- nobody can upload without a login or token ---------------------------------------------------
anon = TestClient(m.app)
r = put(anon, headers=HOME)
check(r.status_code == 403 and "upload token" in r.json()["detail"], "anonymous upload refused")
check(anon.get("/api/admin/me").json() == {"owner": False, "friend": None}, "anonymous: not owner, no token")

# --- owner login ----------------------------------------------------------------------------------
owner = TestClient(m.app)
check(owner.post("/api/admin/login", json={"token": "test-token"}).status_code in (404, 405), "password sign-in endpoint is gone")
check(owner.get("/api/admin/state").status_code == 401, "dashboard API refuses anyone not signed in")
check(owner.get("/api/admin/state", headers={"Authorization": "Bearer test-token"}).status_code == 401, "the admin token no longer works as a login")
owner.cookies.set(admin.SESSION_COOKIE, admin.make_session())  # what the GitHub sign-in callback sets
check(owner.get("/api/admin/me").json()["owner"] is True, "session cookie recognised")
r = put(owner, folder="games/x", name="clip.mp4", headers=HOME)
check(r.status_code == 200 and r.json()["files"][0]["hf_path"].startswith("games/x/"), "owner: any folder, video allowed")
check(put(owner, folder="_admin", headers=HOME).status_code == 400, "owner: internal folders stay protected")
check(put(owner, folder="../x", headers=HOME).status_code == 400, "owner: path tricks refused")
check(put(owner, headers=EVIL).status_code == 403, "owner cookie is useless from another site (CSRF guard)")
check(owner.post("/api/admin/files/mkdir", json={"path": "zzz"}, headers=EVIL).status_code == 401, "admin writes refused cross-site")

# --- upload tokens -------------------------------------------------------------------------------
H = HOME
r = owner.post("/api/admin/token/create", json={"name": "alice", "days": 30}, headers=H)  # one device by default
t = r.json()["token"]
check(r.status_code == 200 and t.startswith("amitcdn_") and len(t) == 72, "token is amitcdn_ + 64 characters")
raw, tid = r.json()["token"], r.json()["id"]
check(raw not in json.dumps(admin._state), "only a hash of the token is stored")
state = owner.get("/api/admin/state").json()
check(state["tokens"][0][0] == tid and "hash" not in state["tokens"][0][1], "token list shows no secret")
check(owner.post("/api/admin/token/create", json={"name": " ", "days": 1}, headers=H).status_code == 400, "name required")
check(owner.post("/api/admin/token/create", json={"name": "x", "days": -1}, headers=H).status_code == 400, "bad days refused")

DEV1, DEV2, DEV3 = "device-aaaaaaaa", "device-bbbbbbbb", "device-cccccccc"
friend = TestClient(m.app)
check(friend.post("/api/friend/login", json={"token": "wrong", "device": DEV1}).status_code == 401, "wrong token refused")
r = friend.post("/api/friend/login", json={"token": raw, "device": DEV1})
check(r.status_code == 200, "friend can sign in with the token")
age = int(r.headers["set-cookie"].lower().split("max-age=")[1].split(";")[0])
check(abs(age - 30 * 86400) < 120, "sign-in lasts as long as the token (30 days)")
check(friend.post("/api/friend/login", json={"token": raw}).status_code == 400, "device id required")
second = TestClient(m.app)
r = second.post("/api/friend/login", json={"token": raw, "device": DEV2})
check(r.status_code == 409 and r.json()["max"] == 1 and len(r.json()["devices"]) == 1, "second device refused, and told who is signed in (limit is 1)")
dev = r.json()["devices"][0]
check(dev["handle"] and dev["label"], "device list has a readable name")
check(DEV1 not in json.dumps(r.json()), "device ids are never sent back")
check(put(second, headers=HOME).status_code == 403, "refused device cannot upload")
r = second.post("/api/friend/login", json={"token": raw, "device": DEV2, "remove": dev["handle"]})
check(r.status_code == 200, "signing the other device out frees its slot")
check(put(second, headers=HOME).status_code == 200, "the new device can upload")
check(put(friend, headers=HOME).status_code == 403, "the signed-out device is out at once")
r = second.get("/api/friend/devices").json()
check(r["max"] == 1 and len(r["devices"]) == 1 and r["devices"][0]["current"], "signed-in device sees its own list")
check(friend.post("/api/friend/login", json={"token": raw, "device": DEV1, "remove": r["devices"][0]["handle"]}).status_code == 200, "and the first device can swap back")
check(friend.post("/api/friend/devices/remove", json={"handle": "nope"}, headers=HOME).status_code == 404, "unknown device handle refused")
check(second.get("/api/friend/devices").status_code == 401, "swapped-out device is signed out")
again = TestClient(m.app)
check(again.post("/api/friend/login", json={"token": raw, "device": DEV1}).status_code == 200, "same device can sign in again (cleared cookies) without using a new slot")
check(friend.get("/api/admin/me").json() == {"owner": False, "friend": "alice"}, "friend recognised")
r = put(friend, headers=HOME)
check(r.status_code == 200 and r.json()["files"][0]["hf_path"].startswith("uploads/"), "friend uploads to uploads")
check(put(friend, folder="third-party", headers=HOME).status_code == 200, "friend uploads to third-party")
check(put(friend, folder="games", headers=HOME).status_code == 400, "friend limited to the public folders")
check(put(friend, name="v.mp4", headers=HOME).status_code == 415, "friend still blocked from videos")
check(put(friend, headers=EVIL).status_code == 403, "friend cookie useless from another site")
check(admin._state["tokens"][tid]["uses"] >= 2 and admin._state["tokens"][tid]["last"] > 0, "use count and last-used tracked")
check(any(r.get("extra") == "token: alice" for r in admin._state["log"]), "upload log shows whose token")
check(friend.post("/api/admin/token/create", json={"name": "x"}, headers=H).status_code == 401, "friend is not an admin")

bearer = TestClient(m.app)
check(put(bearer, headers={"Authorization": "Bearer " + raw, "X-Device": DEV1}).status_code == 200, "token also works as a Bearer header from a known device (scripts)")
check(put(bearer, headers={"Authorization": "Bearer " + raw}).status_code == 403, "Bearer without a device id refused")
check(put(bearer, headers={"Authorization": "Bearer " + raw, "X-Device": DEV3}).status_code == 403, "Bearer from a new device refused when the limit is full")
check(put(bearer, headers={"Authorization": "Bearer " + raw[:-1] + "x", "X-Device": DEV1}).status_code == 403, "altered token refused")

admin._state["tokens"][tid]["exp"] = int(time.time()) - 1
check(put(friend, headers=HOME).status_code == 403, "expired token stops working")
check(TestClient(m.app).post("/api/friend/login", json={"token": raw, "device": DEV1}).status_code == 401, "expired token cannot sign in")
admin._state["tokens"][tid]["exp"] = 0
check(put(friend, headers=HOME).status_code == 200, "no-expiry token works")

owner.post("/api/admin/token/reset", json={"id": tid}, headers=H)
check(put(friend, headers=HOME).status_code == 403, "reset devices signs everyone out at once")
check(friend.post("/api/friend/login", json={"token": raw, "device": DEV2}).status_code == 200, "after a reset a different device can take the slot")
check(owner.get("/api/admin/state").json()["tokens"][0][1]["ndev"] == 1, "admin sees devices used")

# a token that allows two devices
r = owner.post("/api/admin/token/create", json={"name": "bob", "days": 0, "devices": 2}, headers=H)
raw2 = r.json()["token"]
check(admin._state["tokens"][r.json()["id"]]["exp"] == 0, "days 0 means no expiry")
d1, d2, d3 = TestClient(m.app), TestClient(m.app), TestClient(m.app)
check(d1.post("/api/friend/login", json={"token": raw2, "device": DEV1}).status_code == 200
      and d2.post("/api/friend/login", json={"token": raw2, "device": DEV2}).status_code == 200, "two devices allowed when set to 2")
check(d3.post("/api/friend/login", json={"token": raw2, "device": DEV3}).status_code == 409, "third device refused")
check(owner.post("/api/admin/token/create", json={"name": "z", "days": 1, "devices": 0}, headers=H).status_code == 400, "device count validated")

owner.post("/api/admin/token/revoke", json={"id": tid}, headers=H)
check(put(friend, headers=HOME).status_code == 403, "revoked token stops working at once, even with a cookie")
check(put(bearer, headers={"Authorization": "Bearer " + raw, "X-Device": DEV1}).status_code == 403, "revoked token refused as Bearer too")

# --- HTML on the raw domain -----------------------------------------------------------------------
PAGE = b"<html><body><script>alert(1)</script>hi</body></html>"


class FakeResp:
    status_code = 200

    def __init__(self, url):
        ctype = "image/svg+xml" if url.endswith(".svg") else "application/javascript" if url.endswith(".js") else "text/html"
        self.headers = {"Content-Type": ctype, "Content-Length": str(len(PAGE))}

    async def aread(self):
        return PAGE

    async def aclose(self):
        pass

    async def aiter_raw(self):
        yield PAGE


class FakeClient:
    def build_request(self, method, url, headers=None):
        return url

    async def send(self, req, stream=True):
        return FakeResp(req)


m._proxy_client = FakeClient()
raw_c = TestClient(m.app, base_url=f"http://{m.RAW_DOMAIN}")


def get(path):
    r = raw_c.get(path)
    return r.status_code, r.headers.get("content-type", ""), r.headers.get("content-security-policy", ""), r.content


code, ctype, csp, body = get("/uploads/game.html")
check(code == 200 and ctype.startswith("text/plain") and b"cdn-wm" not in body, "HTML is plain text by default")
code, ctype, csp, body = get("/uploads/game.html?viewhtml=true")
check(ctype.startswith("text/html") and "sandbox" in csp and "script-src" not in csp and b"cdn-wm" in body,
      "?viewhtml=true in a public folder: shown, scripts blocked")
code, ctype, csp, body = get("/notamitgamer/site/index.html?viewhtml=true")
check(ctype.startswith("text/html") and csp == "", "?viewhtml=true in the owner's folder: runs normally")
code, ctype, csp, body = get("/notamitgamer/site/index.html")
check(ctype.startswith("text/plain"), "owner's HTML is text without the flag too")
code, ctype, csp, body = get("/uploads/x.svg")
check(ctype.startswith("image/svg") and "sandbox" in csp, "untrusted SVG opened directly cannot run scripts")
code, ctype, csp, body = get("/uploads/lib.js")
check(ctype.startswith("text/javascript") or ctype.startswith("application/javascript"), "JavaScript files are still served as scripts")
code, ctype, csp, body = get("/uploads/game.xhtml?viewhtml=1")
check("sandbox" in csp, "xhtml is covered too")

print("all access checks passed")

# --- put-url, redirects, short links, sync approval, bandwidth cap ---------------------------------
import asyncio  # noqa: E402

import httpx  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app import bandwidth  # noqa: E402

stranger = TestClient(m.app)
r = stranger.post("/api/put-url", json={"url": "https://does-not-resolve.invalid/x"}, headers=HOME)
check(r.status_code == 403, "put-url refuses a stranger before looking at the link")
check(stranger.post("/api/shorten", json={"url": "https://example.com"}, headers=HOME).status_code == 403,
      "short links need a token")


async def redirect_blocked():
    def handler(request):
        return httpx.Response(302, headers={"Location": "https://127.0.0.1/secret"})

    real = m.socket.getaddrinfo
    m.socket.getaddrinfo = lambda host, port: [(2, 1, 6, "", (host if host[0].isdigit() else "93.184.216.34", 0))]
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            async with m._open_public_url(c, "https://example.com/a"):
                return False
    except HTTPException as e:
        return e.status_code == 400
    finally:
        m.socket.getaddrinfo = real


check(asyncio.run(redirect_blocked()), "a redirect to a private address is refused")


def sync(owner_name, owner_id):
    try:
        asyncio.run(admin.gh_check(owner_name, owner_id))
        return 200
    except HTTPException as e:
        return e.status_code


admin.save = fake_loaded
check(sync("newperson", "999") == 403 and admin._state["gh"]["999"]["status"] == "pending",
      "new GitHub account is recorded and refused")
admin._state["gh"]["999"]["status"] = "allowed"
check(sync("newperson", "999") == 200, "approved account may sync")
check(sync("notamitgamer", "1") == 200, "the owner's account always may")

bandwidth.add("big.bin", bandwidth.DAILY_CAP)
check(stranger.get("/api/get/big.bin").status_code == 429, "daily cap pauses downloads")
r = owner.get("/api/admin/bandwidth")
check(r.status_code == 200 and r.json()["top"][0][0] == "big.bin", "owner sees the top files")
check(stranger.get("/api/admin/bandwidth").status_code == 401, "the meter is owner only")

# --- one sign-in page; upload and shortener pages only for signed-in visitors ----------------------
anon2 = TestClient(m.app, follow_redirects=False)
for page in ("/new", "/shorten"):
    r = anon2.get(page)
    check(r.status_code == 303 and r.headers["location"] == f"/login?next={page}", f"{page} asks a stranger to sign in")
    check(owner.get(page, follow_redirects=False).status_code == 200, f"{page} opens for the owner")
r = anon2.get("/login?next=/new")
check(r.status_code == 200 and "Log in to use this page" in r.text, "sign-in page explains why")
check(admin.login_next("https://evil.example") == "/new" and admin.login_next("//evil.example") == "/new",
      "sign-in never redirects off site")
