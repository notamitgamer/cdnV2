"""Offline checks for bot blocking, download limits and the ZIP human check. Run: python tests/test_download_guard.py"""
import os
import sys

os.environ.setdefault("HF_BUCKET_ID", "ci/placeholder")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import PlainTextResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import guard  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok  -", msg)


app = FastAPI()
app.include_router(guard.router)
app.middleware("http")(guard.protect_downloads)


@app.get("/{path:path}")
def any_path(path: str):
    return PlainTextResponse("x" * 10)


site = TestClient(app, base_url="https://cdn.test")
raw = TestClient(app, base_url=f"https://{guard.RAW_DOMAIN}")
bot = {"User-Agent": "python-requests/2.0"}

check(site.get("/api/get/a", headers=bot).status_code == 403, "bot refused on downloads")
check(raw.get("/a", headers=bot).status_code == 200, "scripts may still use raw links")
check(site.get("/ping", headers=bot).status_code == 200, "ping stays open")
guard._files.clear()
guard.FILES_PER_MINUTE = 3
check([site.get("/api/get/a").status_code for _ in range(4)] == [200, 200, 200, 429], "per-minute limit")
check(site.get("/folder").status_code == 200, "browsing is not limited")
guard._files.clear()
guard._bytes.clear()
guard.BYTES_PER_DAY = 15
check([raw.get("/a").status_code for _ in range(3)] == [200, 200, 429], "daily size limit")
guard._files.clear()
guard._bytes.clear()
guard.BYTES_PER_DAY = 10**9
guard.SITE_KEY, guard.SECRET_KEY = "site", "secret"
r = site.get("/api/pack/uploads")
check(r.status_code == 403 and "cf-turnstile" in r.text, "ZIP asks for the human check")
check(site.post("/human", data={"next": "https://evil.example"}).status_code == 400, "no open redirect")
expires = "9999999999"
site.cookies.set(guard.PASS_COOKIE, f"{expires}.{guard._sign('unknown', expires)}")
check(site.get("/api/pack/uploads").status_code == 200, "a passed check allows the ZIP")
print("all download guard checks passed")
