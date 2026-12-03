"""The browser's video check (app/static/videoguard.js) must agree with the server's (app/upload_guard.py).

Run from the repo root:  python tests/test_video_guard_sync.py   (skipped when node is missing)
"""

import json
import os
import shutil
import subprocess
import sys

os.environ.setdefault("HF_BUCKET_ID", "ci/placeholder")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import upload_guard as ug  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok  -", msg)


if not shutil.which("node"):
    print("skip - node not installed")
    sys.exit(0)

SAMPLES = [
    b"\x00\x00\x00\x18ftypisom" + b"\0" * 52, b"\x00\x00\x00\x18ftypheic" + b"\0" * 52,
    b"\x00\x00\x00\x18ftypavif" + b"\0" * 52, b"\x00\x00\x00\x18ftypM4A " + b"\0" * 52,
    b"\x00\x00\x00\x18ftypqt  " + b"\0" * 52, b"\x1a\x45\xdf\xa3" + b"\0" * 60,
    b"RIFF\0\0\0\0AVI " + b"\0" * 52, b"RIFF\0\0\0\0WAVE" + b"\0" * 52,
    b"\x30\x26\xb2\x75\x8e\x66\xcf\x11" + b"\0" * 56, b"FLV\x01" + b"\0" * 60,
    b"\x00\x00\x01\xba" + b"\0" * 60, b"\x00\x00\x01\xb3" + b"\0" * 60,
    b"OggS" + b"\0" * 20 + b"theora" + b"\0" * 34, b"OggS" + b"\0" * 20 + b"vorbis" + b"\0" * 34,
    b"\x89PNG\r\n\x1a\n" + b"\0" * 56, b"hello world" + b"\0" * 53, b"%PDF-1.7" + b"\0" * 56,
]
script = (
    "const g=require('./app/static/videoguard.js');"
    "const s=JSON.parse(process.argv[1]).map(h=>g.sniffVideo(Uint8Array.from(Buffer.from(h,'hex'))));"
    "console.log(JSON.stringify({ext:g.BLOCKED_EXTENSIONS,brands:g.NON_VIDEO_FTYP_BRANDS,sniff:s}))"
)
out = subprocess.run(["node", "-e", script, json.dumps([s.hex() for s in SAMPLES])],
                     cwd=ROOT, capture_output=True, text=True, check=True).stdout
js = json.loads(out)

check(set(js["ext"]) == set(ug.BLOCKED_VIDEO_EXTENSIONS), "blocked extensions match the server's list")
check({b.encode() for b in js["brands"]} == set(ug._NON_VIDEO_FTYP_BRANDS), "non-video ftyp brands match the server's list")
check(js["sniff"] == [ug._sniff_video(s[:64]) for s in SAMPLES], f"sniffing agrees with the server on {len(SAMPLES)} sample files")
