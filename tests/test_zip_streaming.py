"""Offline checks that ZIP downloads stream through disk instead of RAM (no network, no Hugging Face).

A 160 MB folder is zipped against a local file server. The old code held every file plus the finished
archive in memory (~2x the folder size) and got the Render instance killed; this checks the peak stays small.

Run from the repo root:  python tests/test_zip_streaming.py
"""

import glob
import http.server
import io
import os
import resource
import sys
import tempfile
import threading
import zipfile

os.environ.setdefault("HF_BUCKET_ID", "ci/placeholder")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app import storage  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok  -", msg)


MB = 1024 * 1024
FILE_MB, N = 40, 4  # 160 MB of data


class Upstream(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.endswith("missing.bin"):
            self.send_response(404)
            self.end_headers()
            return
        size = FILE_MB * MB if "big" in self.path else 11
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        block = (self.path.encode() * 4096)[:MB]  # compressible, but different per file
        sent = 0
        while sent < size:
            n = min(len(block), size - sent)
            self.wfile.write(block[:n])
            sent += n

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
threading.Thread(target=srv.serve_forever, daemon=True).start()
m.bucket_url = lambda p: f"http://127.0.0.1:{srv.server_port}/{p}"
m.auth_headers = lambda: {}

FILES = {f"big/f{i}.bin": FILE_MB * MB for i in range(N)}
FILES.update({"big/small.txt": 11, "big/missing.bin": 5})


async def fake_list(path):
    return [{"path": p, "size": s} for p, s in FILES.items() if p.startswith(path + "/")]


m.list_files_recursive = fake_list
client = TestClient(m.app)


def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024  # Linux: KB


before = rss_mb()
r = client.get("/api/pack/big")
growth = rss_mb() - before
check(r.status_code == 200 and r.headers["content-type"] == "application/zip", "folder zip returns 200 application/zip")
check(int(r.headers["content-length"]) == len(r.content), "Content-Length matches the body")
z = zipfile.ZipFile(io.BytesIO(r.content))
names = sorted(z.namelist())
check(names == sorted(["f0.bin", "f1.bin", "f2.bin", "f3.bin", "small.txt"]), f"entries are relative to the folder, missing file skipped ({names})")
check(z.testzip() is None, "archive passes its CRC check")
check(len(z.read("f2.bin")) == FILE_MB * MB, "file contents are complete")
# TestClient itself holds the response (~tiny, the data compresses), so growth here is the server's.
check(growth < 80, f"peak memory grew {growth:.0f} MB for {FILE_MB * N} MB of files (limit 80)")
check(not glob.glob(os.path.join(tempfile.gettempdir(), "cdnzip-*")), "temp zip is removed after the download")

# batch zips (files carry hf_path + filename, no 'path')
async def fake_manifest(batch_id):
    return {"files": [{"hf_path": "uploads/ab12-one.png", "filename": "one.png"},
                      {"hf_path": "uploads/cd34-one.png", "filename": "one.png"},
                      {"hf_path": "uploads/ef56-two.txt"}]}


m.get_batch_manifest = fake_manifest
r = client.get("/api/pack-batch/b1")
check(r.status_code == 200, "batch zip returns 200")
names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
check(names == ["one.png", "cd34-one.png", "ef56-two.txt"], f"batch names, duplicates disambiguated ({names})")
check(not glob.glob(os.path.join(tempfile.gettempdir(), "cdnzip-*")), "temp zip removed after batch download")
print("all good")
