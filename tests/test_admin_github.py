"""Offline checks for Sign in with GitHub on /admin (GitHub is faked, no network).

Run from the repo root:  python tests/test_admin_github.py
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('HF_BUCKET_ID', 'ci/placeholder')
os.environ.update(ADMIN_TOKEN='test-token',GITHUB_CLIENT_ID='Iv_x',GITHUB_CLIENT_SECRET='sec',ADMIN_GITHUB_ID='199483577')
from fastapi.testclient import TestClient
import httpx
from app import admin, main as m
class R:
    content=b''
    def __init__(s,j,c=200): s._j=j; s.status_code=c
    def json(s): return s._j
UID={'id':199483577}
class FakeClient:
    def __init__(s,*a,**k): pass
    async def __aenter__(s): return s
    async def __aexit__(s,*a): pass
    async def post(s,url,**k):
        if 'github.com' not in url: return R({},404)
        return R({'access_token':'t' if k['json']['code']=='good' else None})
    async def get(s,url,**k):
        if 'github.com' not in url: return R({},404)
        return R(UID)
admin.httpx.AsyncClient=FakeClient
c=TestClient(m.app,follow_redirects=False,base_url='https://cdn.amit.is-a.dev')
FAILS=[]
def ok(cond,msg):
    print('ok  -' if cond else 'FAIL-',msg)
    if not cond: FAILS.append(msg)
r=c.get('/api/admin/github/login')
ok(r.status_code==302 and 'client_id=Iv_x' in r.headers['location'] and 'cdn.amit.is-a.dev%2Fapi%2Fadmin%2Fgithub%2Fcallback' in r.headers['location'],'login redirects to GitHub with callback')
st=c.cookies.get('cdn_gh_state'); 
ok(c.get('/api/admin/github/callback?code=good&state=bad').headers['location'].startswith('/login?next=/admin&e='),'bad state refused')
c.get('/api/admin/github/login'); st=c.cookies.get('cdn_gh_state')
r=c.get(f'/api/admin/github/callback?code=good&state={st}')
ok(r.status_code==302 and r.headers['location']=='/admin' and 'cdn_session' in r.headers.get('set-cookie',''),'right account gets session')
ok(c.get('/api/admin/me').json()['owner'] is True,'session recognised as owner')
c2=TestClient(m.app,follow_redirects=False,base_url='https://cdn.amit.is-a.dev'); c2.get('/api/admin/github/login'); st2=c2.cookies.get('cdn_gh_state')
UID['id']=1
r=c2.get(f'/api/admin/github/callback?code=good&state={st2}')
ok('not%20allowed' in r.headers['location'] and 'cdn_session' not in r.headers.get('set-cookie',''),'other GitHub account refused')
ok(c2.post('/api/admin/login',json={'token':'test-token'}).status_code in (404,405),'password login endpoint is gone')
ok(c2.get('/admin').headers['location']=='/login?next=/admin','signed-out dashboard goes to the sign-in page')
page=c2.get('/login').text
ok('id="pwbox"' not in page and 'id="usr"' not in page and 'id="tok"' not in page,'page has no username/password fields')
ok('/api/admin/github/login' in page and 'id="token-input"' in page,'page shows Sign in with GitHub')

if FAILS:
    sys.exit(1)
print('all admin GitHub login checks passed')
