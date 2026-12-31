"""Offline checks for the embed allowlist.  Run from the repo root:  python tests/test_embeds.py"""
import os
import sys
import xml.etree.ElementTree as ET

os.environ.setdefault("HF_BUCKET_ID", "ci/placeholder")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.requests import Request  # noqa: E402

from app import admin, embeds  # noqa: E402

OWN = {"cdn.amit.is-a.dev", "raw.cdn.amit.is-a.dev"}


def req(**h):
    return Request({"type": "http", "headers": [(k.replace("_", "-").encode(), v.encode()) for k, v in h.items()]})


def img(referer):
    return req(sec_fetch_dest="image", sec_fetch_site="cross-site", referer=referer)


def check(cond, msg):
    assert cond, msg
    print("ok  -", msg)


ok = lambda r: embeds.allowed(r, OWN)  # noqa: E731
check(ok(img("https://amit.is-a.dev/")) and ok(img("https://x.amit.is-a.dev/")), "own domains embed")
check(not ok(img("https://evil.example/")), "other sites refused")
check(not ok(img("https://evilamit.is-a.dev/")), "look-alike domain refused")
check(not ok(req(sec_fetch_dest="image", sec_fetch_site="cross-site")), "embed hiding its Referer refused")
check(ok(req(sec_fetch_dest="document", referer="https://evil.example/")), "opening a link works")
check(ok(req(user_agent="curl/8")), "curl works")
check(ok(req(user_agent="github-camo (x)")), "GitHub images work")
check(not ok(req(user_agent="Discordbot/2.0")), "chat previews refused by default")
admin._state["embeds"] = {"off": ["github.com", "amit.is-a.dev"], "added": ["evil.example"]}
check(ok(img("https://evil.example/")) and not ok(img("https://amit.is-a.dev/")), "toggles and added domains apply")
check(not ok(req(user_agent="github-camo (x)")), "GitHub off")
admin._state["embeds"] = {"on": False}
check(ok(img("https://nowhere.example/")), "master switch off")
def refusal(dest):
    return embeds.blocked(req(sec_fetch_dest=dest, referer="https://evil.example/"), "https://cdn.amit.is-a.dev/a.png")


for dest, status in (("image", 403), ("script", 200), ("style", 200), ("iframe", 403), ("empty", 403), ("font", 403)):
    r = refusal(dest)
    body = r.body.decode()
    check(r.status_code == status and "Content unavailable" in body and "evil.example" in body
          and "mail@amit.is-a.dev" in body and len(r.body) < 6000, f"{dest}: same notice")
ET.fromstring(refusal("image").body)
check(embeds.link_for("https://c", "https://raw.c", "/api/get/a b.png") == "https://raw.c/a%20b.png", "link is the raw address")
c = embeds.blocked(req(user_agent="github-camo (x)"), "https://c/a.png")
check(b">github.com<" in c.body, "GitHub's proxy is named in the notice")
