"""EYAD TTS Controller - free CPU host (Render free web service, no card). STATELESS on purpose:
the host sleeps after 15 idle minutes and loses memory, so truth always comes from Kaggle + a probe of the gateway.

  GET  /                  landing page for people: wakes Kaggle, shows progress, redirects to the studio when ready
  POST /api/wake          start Kaggle if needed (idempotent, guarded by an asyncio.Lock)       [X-Key]
  POST /api/ensure?wait=  wake + block up to `wait` seconds (max 90) for readiness - n8n loops on it [X-Key]
  GET  /api/status        down | starting | ready | stopping | unknown                           [X-Key]
  POST /api/release       ask the gateway to shut down (refuses while a job runs / a tab is open) [X-Key]
  POST /api/report        the Kaggle kernel publishes its current tunnel URL here (heartbeat every 60 s) [X-Key]
  GET  /healthz           for the host's health check; touches nothing

The permanent link is this service. The tunnel URL is an implementation detail: the kernel reports it, this
process prefers a fresh report over GATEWAY_URL, and falls back to GATEWAY_URL when no report has arrived.
"""
import asyncio
import json
import os
import time

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from collections import defaultdict, deque
import threading

from logic import Controller, parse_kernel_status, same_key, FailureLimiter, GatewayReport, effective_gateway, valid_gateway_url


def _need(name: str) -> str:
    v = os.getenv(name, "").strip()
    if not v:
        raise RuntimeError(f"Missing environment variable {name}")
    return v


GATEWAY_URL = _need("GATEWAY_URL").rstrip("/")            # https://xxxx.ngrok-free.dev
KERNEL = _need("KAGGLE_KERNEL")                            # owner/slug of the pushed Kaggle script
CONTROLLER_KEY = _need("CONTROLLER_KEY")                   # who may wake / release (protects your GPU quota)
SHUTDOWN_KEY = _need("SHUTDOWN_KEY")                       # same value as EYAD_SHUTDOWN_KEY in eyad_secrets.json
KERNEL_DIR = os.getenv("KERNEL_DIR", os.path.join(os.path.dirname(__file__), "kaggle_kernel"))
ACCELERATOR = os.getenv("KAGGLE_ACCELERATOR", "")          # optional: value for `kaggle kernels push --accelerator`
# Without this header Ngrok's free plan can answer API clients with its browser-warning page instead of your gateway.
NGROK_HDR = {"ngrok-skip-browser-warning": "1", "User-Agent": "eyad-controller/1.0"}
# A report older than this is not trusted: the kernel stopped reporting, so the session looks offline.
REPORT_MAX_AGE = float(os.getenv("REPORT_MAX_AGE_SECONDS", "600"))

report_store = GatewayReport()


def current_gateway() -> dict:
    """The reported kernel URL while it is fresh, else the static GATEWAY_URL - plus which one and why."""
    return effective_gateway(report_store.get(), GATEWAY_URL, max_age=REPORT_MAX_AGE)


async def _kaggle(*args, timeout=120):
    p = await asyncio.create_subprocess_exec("kaggle", *args, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "kaggle CLI timed out"
    return p.returncode, out.decode("utf-8", "replace")


async def probe():
    started = time.perf_counter()
    url = current_gateway()["url"]
    try:
        async with httpx.AsyncClient(timeout=6, headers=NGROK_HDR) as c:
            r = await c.get(f"{url}/health")
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        if r.status_code != 200: return None
        d = r.json()
    except Exception:
        return None
    gpu = d.get("gpu", "unavailable")
    components = d.get("components") or {}
    gpu_status = (components.get("gpu") or {}).get("status")
    devices = d.get("gpu_devices") or []
    ready = d.get("status") == "ok" and d.get("fish_speech") == "ready"
    return {"ready": ready, "lifecycle": d.get("lifecycle"), "fish_speech": d.get("fish_speech"),
            "gateway_status": d.get("gateway", "ready"), "gpu": gpu,
            "gpu_status": gpu_status or ("ready" if gpu == "ready" else "unavailable"),
            "gpu_devices": devices, "gpu_count": len(devices),
            "gateway_latency_ms": elapsed_ms, "components": components}


async def kernel_status():
    rc, out = await _kaggle("kernels", "status", KERNEL, timeout=60)
    return parse_kernel_status(out, rc)


async def push():
    args = ["kernels", "push", "-p", KERNEL_DIR] + (["--accelerator", ACCELERATOR] if ACCELERATOR else [])
    rc, out = await _kaggle(*args)
    if rc != 0:
        raise HTTPException(502, f"kaggle kernels push failed: {out[-400:]}")


ctl = Controller(probe, kernel_status, push)
app = FastAPI(title="EYAD TTS Controller", docs_url=None, redoc_url=None)
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


auth_failures = FailureLimiter()


def _auth(x_key, request):
    ip = request.client.host if request.client else "unknown"
    if not same_key(x_key, CONTROLLER_KEY):
        retry = auth_failures.failed((ip, request.url.path))
        if retry: raise HTTPException(429, "Too many invalid X-Key attempts", headers={"Retry-After": str(retry)})
        raise HTTPException(401, "Invalid or missing X-Key")


async def _wait_ready(seconds: float) -> dict:
    end = time.monotonic() + seconds
    while True:
        pr = await probe()
        if pr and pr["ready"]:
            return {"state": "ready", "gateway": pr}
        if time.monotonic() >= end:
            return {"state": "starting", "gateway": pr}
        await asyncio.sleep(5)


@app.get("/healthz", include_in_schema=False)
async def healthz():
    return {"ok": True}


@app.post("/api/wake")
async def wake(request: Request, x_key: str | None = Header(default=None, alias="X-Key")):
    _auth(x_key, request)
    res = await ctl.ensure_up()
    if res["state"] == "unknown":
        raise HTTPException(503, "Cannot read Kaggle status; refusing to start a run blindly (could duplicate a session). "
                                 "Check KAGGLE credentials / the kernel id.")
    return res


@app.post("/api/ensure")
async def ensure(request: Request, wait: int = Query(60, ge=0, le=90), x_key: str | None = Header(default=None, alias="X-Key")):
    _auth(x_key, request)
    res = await ctl.ensure_up()
    if res["state"] == "unknown":
        raise HTTPException(503, "Cannot read Kaggle status; refusing to start a run blindly.")
    if res["state"] in ("starting",) and wait:
        res = {**res, **(await _wait_ready(wait))}
    return {**res, "ready": res["state"] == "ready", "gateway_url": current_gateway()["url"]}


@app.get("/api/status")
async def status(request: Request, x_key: str | None = Header(default=None, alias="X-Key")):
    _auth(x_key, request)
    gw_now = current_gateway()
    snap = await ctl.snapshot()
    gateway = snap.get("gateway") or {}
    state = snap.get("state", "unknown")
    if state == "ready": stage = 5
    elif gateway.get("gpu_status") == "ready": stage = 4
    elif gateway: stage = 3
    elif state in ("starting", "stopping"): stage = 2
    else: stage = 1
    return {**snap, "ready": state == "ready", "gateway_url": gw_now["url"],
            "gateway_source": gw_now["source"],
            "gateway_reported_age_seconds": gw_now["age_seconds"],
            "gateway_offline": gw_now["offline"],
            "stage": stage, "stage_count": 5,
            "gpu_status": gateway.get("gpu_status", "unreachable") if gateway else "unreachable",
            "gpu_devices": gateway.get("gpu_devices", []), "gpu_count": gateway.get("gpu_count"),
            "gateway_latency_ms": gateway.get("gateway_latency_ms"), "lifecycle": gateway.get("lifecycle")}


@app.post("/api/report")
async def report(request: Request, x_key: str | None = Header(default=None, alias="X-Key")):
    """The kernel says where its tunnel is now. This is what keeps the link permanent."""
    _auth(x_key, request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, 'body must be JSON: {"gateway_url": "https://..."}')
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    url = str(body.get("gateway_url") or "").strip()
    if not valid_gateway_url(url):
        raise HTTPException(400, "gateway_url must be a plain http(s) address with a host")
    report_store.set(url, job=str(body.get("job") or "")[:32] or None)
    return {"ok": True, "gateway_url": url.rstrip("/"), "stored_at": round(time.time(), 1)}


@app.post("/api/release")
async def release(request: Request, force: bool = False, x_key: str | None = Header(default=None, alias="X-Key")):
    _auth(x_key, request)
    if not await probe():
        return {"released": False, "reason": "gateway_not_reachable", "state": (await ctl.snapshot())["state"]}
    try:
        async with httpx.AsyncClient(timeout=20, headers=NGROK_HDR) as c:
            r = await c.post(f"{current_gateway()['url']}/shutdown", params={"force": str(force).lower()},
                             headers={"X-Key": SHUTDOWN_KEY})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"gateway unreachable: {type(e).__name__}") from e
    if r.status_code == 409:
        return JSONResponse(status_code=409, content={"released": False, "reason": "in_use", "detail": r.json().get("detail")})
    if r.status_code != 200:
        raise HTTPException(502, f"gateway answered {r.status_code}")
    return {"released": True, "note": "Kaggle run ends within ~1-3 minutes; confirm with GET /api/status -> down."}


LANDING = """<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>EYAD TTS 3.1</title><style>
*{box-sizing:border-box}:root{--banner-aspect:2.172}body{margin:0;background:#050914;color:#f4f7ff;font-family:system-ui,Arial,sans-serif}main{width:min(1100px,96vw);margin:24px auto}
.hero{aspect-ratio:var(--banner-aspect);overflow:hidden;border-radius:22px;mask-image:linear-gradient(to bottom,#000 0,#000 calc(100% - 24px),transparent 100%);-webkit-mask-image:linear-gradient(to bottom,#000 0,#000 calc(100% - 24px),transparent 100%)}.hero img{display:block;width:100%;height:100%;object-fit:cover;object-position:top}
.panel{margin-top:-8px;padding:20px;border:1px solid #244d79;border-radius:22px;background:linear-gradient(145deg,rgba(8,18,38,.96),rgba(5,10,24,.96));box-shadow:0 12px 45px #001b3a99}
h1{font-size:clamp(22px,4vw,34px);margin:0 0 6px}.sub{color:#a9c9e8}.stage{display:flex;justify-content:space-between;gap:12px}.track{height:13px;background:#142b46;border-radius:20px;overflow:hidden;margin:12px 0}.fill{height:100%;background:linear-gradient(90deg,#087bff,#00e1ff);width:0}
.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:16px}.metric{padding:14px;border:1px solid #21476b;border-radius:14px;background:#0b1a2d}.metric b{display:block;color:#58ddff;font-size:18px;margin-top:6px;overflow-wrap:anywhere}.metric span{font-size:13px;color:#a9c7df}
button{border:0;border-radius:12px;padding:13px 24px;font:inherit;font-weight:700;color:#001324;background:linear-gradient(90deg,#12baff,#48e7ff);cursor:pointer}input{font:inherit;padding:12px;border-radius:10px;background:#081528;border:1px solid #315879;color:white;min-width:230px}.note{color:#9db6ce;font-size:12px;margin-top:14px}.hide{display:none!important}
@media(max-width:700px){main{width:100%;margin:0}.hero{aspect-ratio:var(--banner-aspect);border-radius:0 0 16px 16px}.panel{margin:4px 12px 18px;padding:16px}.metrics{grid-template-columns:1fr}.metric{padding:16px}.metric b{font-size:20px}.stage{flex-direction:column}}
</style><main><div class="hero"><img src="/static/eyad-banner.webp" alt="EYAD TTS 3.1"></div><section class="panel"><h1>تشغيل EYAD TTS 3.1</h1><p class="sub" id="message">أدخل مفتاح التشغيل لبدء السيرفر.</p>
<div class="stage"><strong id="stage">المرحلة — من 5</strong><span id="elapsed">الوقت المنقضي: —</span></div><div class="track"><div class="fill" id="fill"></div></div>
<div class="metrics"><div class="metric"><span>حالة السيرفر</span><b id="server">—</b></div><div class="metric"><span>GPU</span><b id="gpu">—</b></div><div class="metric"><span>الإغلاق التلقائي بعد</span><b id="idle">—</b></div><div class="metric"><span>زمن وصول البوابة</span><b id="latency">—</b></div></div>
<div><form id="form"><input id="key" type="password" placeholder="مفتاح التشغيل"><button>تشغيل السيرفر</button></form><button id="open" class="hide">افتح الاستوديو</button></div><p class="note">هذا التاب لا يُبقي السيرفر مستيقظًا؛ التاب الذي يعمل بالـ ping هو تاب الاستوديو.</p></section></main>
<script>
const $=id=>document.getElementById(id),saved=localStorage.getItem('eyad_ctl_key')||'',labels={down:'متوقف',starting:'قيد التشغيل',ready:'جاهز',stopping:'جارٍ الإيقاف',unknown:'غير معروف'};let started=0,gw='',timer,redirected=false;
const fmt=s=>s==null?'—':String(Math.floor(Math.max(0,s)/60)).padStart(2,'0')+':'+String(Math.floor(Math.max(0,s)%60)).padStart(2,'0');
async function api(p,m='GET'){let r=await fetch(p,{method:m,headers:{'X-Key':localStorage.getItem('eyad_ctl_key')||''}});if(r.status===401){localStorage.removeItem('eyad_ctl_key');throw Error('مفتاح التشغيل غير صحيح')}if(!r.ok)throw Error('تعذر الاتصال ('+r.status+')');return r.json()}
function render(s){let state=s.state||'unknown',n=s.stage||1;$('server').textContent=labels[state]||'غير معروف';$('stage').textContent='المرحلة '+n+' من 5';$('fill').style.width=[0,8,28,52,76,100][n]+'%';$('gpu').textContent=s.gpu_status==='unreachable'?'غير واصل':s.gpu_status==='unavailable'?'الخدمة تعمل بدون CUDA':(s.gpu_devices||[]).length?(s.gpu_devices.map(x=>(x.name||'GPU')+(x.vram_allocated_mb!=null?' · '+x.vram_allocated_mb+' MB':(x.memory_used_mb!=null?' · '+x.memory_used_mb+' MB':''))).join('، ')+' ('+(s.gpu_count??'—')+')'):'—';let l=s.lifecycle||{};$('idle').textContent=l.busy?'شغل جاري':fmt(l.seconds_left);$('latency').textContent=s.gateway_latency_ms==null?'—':s.gateway_latency_ms+' ms';let off=!!s.gateway_offline;gw=off?'':(s.gateway_url||gw);let go=!off&&state==='ready'&&!redirected&&typeof s.gateway_url==='string'&&/^https:\/\//.test(s.gateway_url);$('message').textContent=off?'الجلسة مش متصلة: الكيرنل وقف يبلّغ عن عنوانه من أكتر من 10 دقايق. استنى دقيقة وحدّث الصفحة، ولو فضلت كده اضغط تشغيل السيرفر.':(go?'الموديل جاهز. جاري تحويلك للاستوديو...':(state==='ready'?'الموديل جاهز. تقدر تدخل الاستوديو.':'جاري تجهيز مكونات التشغيل...'));$('open').classList.toggle('hide',off||state!=='ready');$('form').classList.toggle('hide',off?false:!!localStorage.getItem('eyad_ctl_key'));if(go){redirected=true;setTimeout(()=>location.replace(gw),700)}}
async function poll(){try{let s=await api('/api/status');render(s);clearTimeout(timer);timer=setTimeout(poll,s.ready?20000:5000)}catch(e){$('message').textContent=e.message;timer=setTimeout(poll,5000)}}
$('form').onsubmit=async e=>{e.preventDefault();localStorage.setItem('eyad_ctl_key',$('key').value.trim());started=Date.now();$('form').classList.add('hide');try{await api('/api/wake','POST');poll()}catch(x){$('message').textContent=x.message;$('form').classList.remove('hide')}};
$('open').onclick=()=>{if(gw)location.href=gw};if(saved){started=Date.now();$('form').classList.add('hide');api('/api/wake','POST').then(poll).catch(e=>{$('message').textContent=e.message;$('form').classList.remove('hide')})}
setInterval(()=>{if(started)$('elapsed').textContent='الوقت المنقضي: '+fmt((Date.now()-started)/1000)},1000);
</script></html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def home():
    return LANDING.replace("__GW__", json.dumps(GATEWAY_URL))
