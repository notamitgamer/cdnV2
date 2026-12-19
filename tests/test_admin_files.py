"""Offline checks for the admin file manager (no network, no Hugging Face).

Run from the repo root:  python tests/test_admin_files.py
"""

import os
import sys

os.environ.setdefault("HF_BUCKET_ID", "ci/placeholder")
os.environ["ADMIN_TOKEN"] = "test-token"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app import admin, storage  # noqa: E402

BUCKET = {"uploads/a.png": b"a", "docs/x/1.txt": b"one", "docs/x/2.txt": b"two", "_logs/h.log": b"h"}


class Item:
    def __init__(self, path, data=None):
        self.path, self.type = path, "file" if data is not None else "directory"
        if data is not None:
            self.size, self.xet_hash = len(data), path


class Api:
    def list_bucket_tree(self, _id, prefix=None, recursive=False):
        out = {}
        for p, d in BUCKET.items():
            if prefix and not (p == prefix or p.startswith(prefix + "/")):
                continue
            rest = p[len(prefix) + 1:] if prefix else p
            if recursive or "/" not in rest:
                out[p] = Item(p, d)
            else:
                q = (prefix + "/" if prefix else "") + rest.split("/")[0]
                out[q] = Item(q)
        return list(out.values())

    def batch_bucket_files(self, _id, add=(), copy=(), delete=()):
        for src, dst in add or ():
            BUCKET[dst] = src if isinstance(src, bytes) else open(src, "rb").read()
        for _t, _r, h, dst in copy or ():
            BUCKET[dst] = BUCKET[h]
        for p in delete or ():
            del BUCKET[p]


storage.api = Api()
storage._ensure_bucket = lambda: None
c = TestClient(m.app)
H = {"Origin": "http://testserver", "Cookie": f"{admin.SESSION_COOKIE}={admin.make_session()}"}  # the owner session GitHub sign-in sets


def post(url, **kw):
    return c.post("/api/admin/files/" + url, headers=H, **kw).status_code


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok  -", msg)


check(c.get("/api/admin/files").status_code == 401, "needs the token")
names = [i["name"] for i in c.get("/api/admin/files", headers=H).json()["items"]]
check(names == ["docs", "uploads"], "root lists folders, internal ones hidden")
up = lambda: post("upload", files={"file": ("n.txt", b"hi")}, data={"folder": "new/place"})
check(up() == 200 and BUCKET["new/place/n.txt"] == b"hi", "upload to any folder, name kept")
check(up() == 409, "no silent overwrite")
check(post("mkdir", json={"path": "empty"}) == 200 and "empty/.keep" in BUCKET, "new folder")
check(storage._is_hidden_path("empty/.keep"), "placeholder hidden")
check(post("move", json={"src": "docs/x", "dst": "docs/y"}) == 200
      and "docs/y/2.txt" in BUCKET and "docs/x/2.txt" not in BUCKET, "move folder")
check(post("move", json={"src": "docs/y", "dst": "uploads"}) == 409, "move won't merge")
check(post("delete", json={"path": "docs/y"}) == 200 and "docs/y/1.txt" not in BUCKET, "delete folder")
for bad in ("", "_logs", "_admin/state.enc", "a/../b"):
    check(post("delete", json={"path": bad}) == 400, f"protected: {bad!r}")
