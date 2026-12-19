"""Sign-in page with a honeypot button.

/signin shows two buttons. "Sign in with GitHub" goes to the real owner login (/admin).
The second one is bait: it claims to let the owner in without credentials. It never grants anything.
Pressing it flashes the screen red and white for 3 seconds, then bans that IP from the whole site for
BAN_SECONDS. The ban is held in memory, so a restart clears it.

Never banned: an IP listed in TRAP_ALLOW_IPS (comma separated, set in the host's environment so
addresses are not committed to a public repo) and anyone with a valid owner session.
A protected visitor still sees the whole show, so the page can be tested, but nothing is recorded.
"""
import os
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .admin import is_owner, _valid_session, SESSION_COOKIE
from .upload_guard import get_client_ip

BAN_SECONDS = 60
ALLOW_IPS = {p.strip() for p in os.getenv("TRAP_ALLOW_IPS", "").split(",") if p.strip()}

router = APIRouter()
_bans: dict[str, float] = {}


def _protected(request: Request, ip: str) -> bool:
    return ip in ALLOW_IPS or is_owner(request)


def ban_left(request: Request) -> int:
    """Seconds left on this visitor's ban, 0 if none. Cheap enough to run on every request."""
    if not _bans:
        return 0
    ip = get_client_ip(request)
    until = _bans.get(ip)
    if not until:
        return 0
    left = until - time.time()
    if left <= 0:
        _bans.pop(ip, None)
        return 0
    if _protected(request, ip):
        return 0
    return int(left) + 1


def banned_response(left: int) -> HTMLResponse:
    return HTMLResponse(
        _BANNED_PAGE.replace("__LEFT__", str(left)),
        status_code=403,
        headers={"Retry-After": str(left), "Cache-Control": "no-store", "X-Robots-Tag": "noindex"},
    )


@router.get("/signin", response_class=HTMLResponse)
async def signin_page(request: Request):
    if _valid_session(request.cookies.get(SESSION_COOKIE)):  # already signed in: skip the form
        return RedirectResponse("/admin", status_code=302, headers={"Cache-Control": "no-store"})
    return HTMLResponse(_SIGNIN_PAGE, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


@router.post("/api/trap/trigger")
async def trap_trigger(request: Request):
    ip = get_client_ip(request)
    if not _protected(request, ip):
        now = time.time()
        for k in [k for k, v in _bans.items() if v <= now]:  # drop expired entries
            del _bans[k]
        _bans[ip] = now + BAN_SECONDS + 3  # the 3 s of flashing happens first
    return JSONResponse({"seconds": BAN_SECONDS}, headers={"Cache-Control": "no-store"})


_STYLE = (
    "@font-face{font-family:'Plex Sans';font-weight:400;font-display:swap;src:url(/static/fonts/plex-sans-400.woff2) format('woff2')}"
    "@font-face{font-family:'Plex Sans';font-weight:600;font-display:swap;src:url(/static/fonts/plex-sans-600.woff2) format('woff2')}"
    "@font-face{font-family:'Plex Sans';font-weight:700;font-display:swap;src:url(/static/fonts/plex-sans-700.woff2) format('woff2')}"
    "@font-face{font-family:'Plex Mono';font-weight:600;font-display:swap;src:url(/static/fonts/plex-mono-600.woff2) format('woff2')}"
    "*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
    "background:#0c0c0d;color:#f2f2f3;font:16px/1.55 'Plex Sans','Noto Sans',system-ui,sans-serif;padding:16px}"
)

_SIGNIN_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><meta name="color-scheme" content="dark"><title>Sign in · amit/cdn</title>
<link rel="icon" href="/static/icons/favicon-32x32.png">
<style>""" + _STYLE + """
a.back{position:fixed;top:14px;left:16px;display:flex;align-items:center;gap:6px;color:#9a9aa2;text-decoration:none;font-size:14px}
.card{width:100%;max-width:420px;border:1px solid #2a2a2e;background:#121214;padding:28px}
.card img{width:44px;height:44px;display:block;margin-bottom:18px}
h1{margin:0 0 6px;font-size:26px}p{margin:0 0 16px;color:#9a9aa2}
button{width:100%;padding:13px;border:0;font:inherit;cursor:pointer;margin-top:12px;background:#f2f2f3;color:#0c0c0d}
button.alt{background:transparent;color:#f2f2f3;border:1px solid #3a3a40}
.hint{margin:6px 0 0;font-size:13px;color:#9a9aa2}
#flash{position:fixed;inset:0;display:none;z-index:9;animation:f .25s steps(1) infinite}
@keyframes f{0%{background:#e5192d}50%{background:#fff}}
#ban{position:fixed;inset:0;display:none;z-index:10;background:#0c0c0d;align-items:center;justify-content:center;
text-align:center;padding:24px;color:#ff5a67;font-size:22px}
#ban small{display:block;color:#9a9aa2;font-size:15px;margin-top:10px}
</style></head><body>
<a class="back" href="/"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg>Home</a>
<main class="card">
<img src="/static/icons/logo.svg" alt="">
<h1>Sign in</h1>
<p>Sign in to manage files, uploads and access.</p>
<button id="gh" onclick="location.href='/admin'">Sign in with GitHub</button>
<p class="hint" style="margin-top:22px">If you are the owner, use this button to log in temporarily without credentials.</p>
<button class="alt" id="bait">Owner temporary login</button>
</main>
<div id="flash"></div>
<div id="ban"><div>You have been banned from the CDN for 1 minute.<b id="t" style="display:block;font:600 56px/1.2 'Plex Mono',ui-monospace,monospace;color:#f2f2f3;margin:14px 0 4px">1:00</b><small>Time left. You can't see or do anything here until it ends.</small></div></div>
<script>
document.getElementById('bait').addEventListener('click',function(){
  var b=this;if(b.dataset.done)return;b.dataset.done=1;
  try{fetch('/api/trap/trigger',{method:'POST',keepalive:true}).catch(function(){})}catch(e){}
  document.getElementById('flash').style.display='block';
  setTimeout(function(){
    document.getElementById('flash').style.display='none';
    document.getElementById('ban').style.display='flex';
    var end=Date.now()+60000,t=document.getElementById('t');
    setInterval(function(){var n=Math.max(0,Math.ceil((end-Date.now())/1000));
      t.textContent=Math.floor(n/60)+':'+('0'+n%60).slice(-2);if(n<=0)location.href='/'},250);
  },3000);
});
</script></body></html>"""

_TIMER_JS = """function fmt(t){var m=Math.floor(t/60),x=t%60;return m+':'+(x<10?'0':'')+x}"""

_BANNED_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Banned</title>
<style>""" + _STYLE + """
div{text-align:center;color:#ff5a67;font-size:22px}small{display:block;color:#9a9aa2;font-size:15px;margin-top:10px}
b{display:block;font:600 56px/1.2 'Plex Mono',ui-monospace,monospace;color:#f2f2f3;margin:14px 0 4px}
</style></head><body><div>You have been banned from the CDN.
<b id="t">0:00</b>
<small>Time left. You can't see or do anything here until it ends.</small></div>
<script>""" + _TIMER_JS + """
var end=Date.now()+__LEFT__*1000,e=document.getElementById('t');
function tick(){var n=Math.max(0,Math.ceil((end-Date.now())/1000));e.textContent=fmt(n);if(n<=0)location.reload()}
tick();setInterval(tick,250)</script>
</body></html>"""
