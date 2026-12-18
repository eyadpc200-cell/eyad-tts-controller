# EYAD TTS 3.1 - Kaggle launcher cell (Ngrok + lifecycle). Replaces the old cell; contains NO secrets.
# Secrets are read from: environment -> Kaggle Secrets (interactive notebooks) -> a PRIVATE Dataset file
# /kaggle/input/<any>/eyad_secrets.json  (use this one when the notebook is started by the Controller / API push).
# eyad_secrets.json = {"NGROK_AUTHTOKEN": "...", "NGROK_DOMAIN": "xxx.ngrok-free.dev",
#                      "EYAD_STATIC_API_KEY": "...(>=24 chars)", "EYAD_SHUTDOWN_KEY": "...(>=24 chars)",
#                      "CONTROLLER_URL": "https://eyad-controller.onrender.com", "CONTROLLER_KEY": "...(same value as Render)"}
# CONTROLLER_URL / CONTROLLER_KEY are optional: without them the run just never publishes its tunnel URL.
import os, glob, json, time, shutil, subprocess, requests
from pathlib import Path

WORK = Path("/kaggle/working")
FLAG = WORK / ".eyad_shutdown"            # written by the gateway right before it exits
AUDIT = WORK / "shutdown_audit.log"       # proof, readable in the notebook Output tab after the run ends


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout


# 1. clean leftovers (same as before) + stale flag from an earlier run in this same session
subprocess.run("pkill -f 'uvicorn|KAGGLE_START|fish-speech|fish_speech|ngrok' || true", shell=True)
subprocess.run("fuser -k 8080/tcp 8000/tcp 4040/tcp 2>/dev/null || true", shell=True)
FLAG.unlink(missing_ok=True)

# 2. secrets
_file_secrets = {}
for _p in glob.glob("/kaggle/input/**/eyad_secrets.json", recursive=True):
    try:
        _file_secrets = json.loads(Path(_p).read_text(encoding="utf-8")); break
    except Exception:
        pass


def secret(name, default=None):
    v = os.getenv(name) or _file_secrets.get(name)
    if not v:
        try:
            from kaggle_secrets import UserSecretsClient
            v = UserSecretsClient().get_secret(name)
        except Exception:
            v = None
    return v or default


NGROK_TOKEN, NGROK_DOMAIN = secret("NGROK_AUTHTOKEN"), secret("NGROK_DOMAIN")
API_KEY, SHUTDOWN_KEY = secret("EYAD_STATIC_API_KEY"), secret("EYAD_SHUTDOWN_KEY", "")
# the permanent link: this run tells the Controller where its tunnel is (optional, see report_controller below)
CONTROLLER_URL, CONTROLLER_KEY = (secret("CONTROLLER_URL") or "").rstrip("/"), (secret("CONTROLLER_KEY") or "")
assert NGROK_TOKEN and NGROK_DOMAIN, "NGROK_AUTHTOKEN / NGROK_DOMAIN missing"
assert API_KEY and len(API_KEY) >= 24, "EYAD_STATIC_API_KEY missing or shorter than 24 chars"
if len(SHUTDOWN_KEY) < 24:
    print("[WARN] EYAD_SHUTDOWN_KEY missing/short: /shutdown stays disabled; only the idle timer will stop the session.")
    SHUTDOWN_KEY = ""

# 3. find KAGGLE_START.py
start_files = glob.glob("/kaggle/input/**/KAGGLE_START.py", recursive=True)
assert start_files, "KAGGLE_START.py not found - is the project Dataset attached?"
src_dir = Path(start_files[0]).parent
print(f"[SOURCE] {src_dir}")

# 4. environment inherited by START -> gpu / gateway / tunnel (nothing here is printed)
os.environ.update({
    "EYAD_TUNNEL_PROVIDER": "ngrok", "NGROK_DOMAIN": NGROK_DOMAIN, "NGROK_AUTHTOKEN": NGROK_TOKEN,
    "EYAD_STATIC_API_KEY": API_KEY,
    # lifecycle (read by app/lifecycle.py)
    "LIFECYCLE_ENABLED": "1",
    "IDLE_TIMEOUT_SECONDS": "300",
    "SHUTDOWN_KEY": SHUTDOWN_KEY, "SHUTDOWN_FLAG_FILE": str(FLAG),
    "MAX_SESSION_SECONDS": "39600",       # 11 h: stop by ourselves before Kaggle's 12 h cap
    # inherited by KAGGLE_START, which publishes the tunnel URL to the Controller (empty = reporting off)
    "CONTROLLER_URL": CONTROLLER_URL, "CONTROLLER_KEY": CONTROLLER_KEY,
})

# 5. patched START (Ngrok v3 url=, torchaudio, funasr) - unchanged logic
patched_file = WORK / "KAGGLE_START_PATCHED.py"
code = (src_dir / "KAGGLE_START.py").read_text(encoding="utf-8")
if 'ngrok.connect(' in code:   # only the old pyngrok branch needs the v3 url= rewrite
    code = code.replace('domain=domain', 'url=f"https://{domain}"')
patch_snippet = '''
# --- AUTO PATCH: torchaudio + funasr ---
import subprocess as _sp, sys as _sys
from pathlib import Path as _Path
_ref = _Path("/kaggle/working/EYAD-TTS-3.0/fish-speech/tools/inference_engine/reference_loader.py")
if _ref.exists():
    _c = _ref.read_text(encoding="utf-8")
    _old = "backends = torchaudio.list_audio_backends()"
    _new = 'backends = torchaudio.list_audio_backends() if hasattr(torchaudio, "list_audio_backends") else ["soundfile"]'
    if _old in _c and _new not in _c:
        _ref.write_text(_c.replace(_old, _new), encoding="utf-8")
        print("[PATCHED] Fixed torchaudio.list_audio_backends() in reference_loader.py")
try:
    import funasr as _funasr
except ImportError:
    print("[INSTALL] Installing funasr==1.2.6...")
    _sp.check_call([_sys.executable, "-m", "pip", "install", "-q", "funasr==1.2.6"])
# --- END AUTO PATCH ---
'''
if 'print("CUDA:' in code:
    code = code.replace('print("CUDA:', patch_snippet + '\nprint("CUDA:', 1)
elif "CUDA:" in code:
    idx = code.find("CUDA:"); ls = code.rfind("\n", 0, idx) + 1
    code = code[:ls] + patch_snippet + "\n" + code[ls:]
patched_file.write_text(code, encoding="utf-8")

# 6. boot the project (GPU service + tunnel + gateway + Fish warm-up)
os.chdir(src_dir)
if subprocess.call(["python", str(patched_file)]) != 0:
    raise RuntimeError("KAGGLE_START_PATCHED.py failed - read the logs above.")

# 7. keep-alive + watchdog. The cell must END when the gateway stops: in a pushed (batch) run, the end of the
#    run is what releases the T4. /health is used for monitoring only - the gateway ignores it for idleness.
import requests
H = {"ngrok-skip-browser-warning": "1"}
LOG = WORK / "EYAD-TTS-3.0" / "logs"; LOG.mkdir(parents=True, exist_ok=True)


def ngrok_bin():
    p = shutil.which("ngrok")
    if p:
        return p
    try:
        from pyngrok import conf
        return conf.get_default().ngrok_path
    except Exception:
        return "ngrok"


def start_ngrok():
    subprocess.run("pkill -f 'ngrok http' || true", shell=True); time.sleep(1)
    b = ngrok_bin()
    subprocess.run([b, "config", "add-authtoken", NGROK_TOKEN], check=False, capture_output=True)
    d = (NGROK_DOMAIN or "").strip()
    reserved = ("." in d) and not d.startswith("rd_")   # same rule as KAGGLE_START: the Free plan rejects custom hostnames
    args = [b, "http"] + ([f"--url=https://{d}"] if reserved else []) + ["--log=stdout", "8000"]
    subprocess.Popen(args, stdout=open(LOG / "tunnel_watch.log", "w"), stderr=subprocess.STDOUT)
    print(f"[NGROK] (re)started tunnel on https://{d}" if reserved else
          "[NGROK] (re)started tunnel on a random URL (NGROK_DOMAIN is not a reserved hostname)", flush=True)


def ngrok_alive():
    try:
        r = requests.get("http://127.0.0.1:4040/api/tunnels", timeout=5)
        return r.status_code == 200 and NGROK_DOMAIN in r.text
    except Exception:
        return False


def gateway_health():
    try:
        return requests.get("http://127.0.0.1:8000/health", timeout=10).status_code
    except Exception:
        return None


def gateway_gone(timeout=150):
    end = time.time() + timeout            # the gateway may be doing its final backup before it exits
    while time.time() < end:
        if gateway_health() is None:
            return True
        time.sleep(3)
    return False


def current_public_url():
    """The tunnel address that is live right now: the agent's own report on :4040, else a reserved domain."""
    try:
        r = requests.get("http://127.0.0.1:4040/api/tunnels", timeout=5)
        for t in r.json().get("tunnels") or []:
            u = (t.get("public_url") or "").rstrip("/")
            if u.startswith("https://"):
                return u
    except Exception:
        pass
    d = (NGROK_DOMAIN or "").strip().strip("/")
    return f"https://{d}" if ("." in d and not d.startswith("rd_")) else None


def report_controller(url, job="alive"):
    """Tell the Controller where the gateway is; it owns the permanent link. Never fatal."""
    if not (CONTROLLER_URL and CONTROLLER_KEY and url):
        return False
    try:
        r = requests.post(f"{CONTROLLER_URL}/api/report", json={"gateway_url": url, "job": job},
                          headers={"X-Key": CONTROLLER_KEY}, timeout=15)
        if 200 <= r.status_code < 300:
            return True
        print(f"[REPORT] warn: controller answered {r.status_code}: {r.text[:200]}", flush=True)
    except Exception as exc:
        print(f"[REPORT] warn: controller unreachable ({type(exc).__name__})", flush=True)
    return False


if not (CONTROLLER_URL and CONTROLLER_KEY):
    print("[REPORT] off: CONTROLLER_URL and/or CONTROLLER_KEY not set - the Controller will keep using its static GATEWAY_URL", flush=True)


print("\n" + "=" * 60)
print(f"[READY] https://{NGROK_DOMAIN}   (idle timeout {os.environ['IDLE_TIMEOUT_SECONDS']}s)")
print("=" * 60, flush=True)
if not ngrok_alive():
    start_ngrok(); time.sleep(5)

reason, fails, last_check, reported_url = None, 0, 0.0, None
while reason is None:
    if FLAG.exists():
        try: reason = "gateway_flag:" + json.loads(FLAG.read_text()).get("reason", "?")
        except Exception: reason = "gateway_flag"
        break
    if time.time() - last_check >= 60:
        last_check = time.time()
        gw = gateway_health()
        fails = fails + 1 if gw is None else 0
        if fails >= 3:
            reason = "gateway_dead"; break
        if not ngrok_alive():
            print(f"[WARN] ngrok dropped, restarting (gateway={gw})", flush=True); start_ngrok()
        else:
            print(f"[ALIVE] gateway={gw} ngrok=OK", flush=True)
        # keep the Controller's copy of this session's address fresh (60 s heartbeat = REPORT_MAX_AGE on the controller)
        url_now = current_public_url()
        if url_now and url_now != reported_url:
            if report_controller(url_now, job="ready"):
                print(f"[REPORT] gateway_url={url_now} -> controller", flush=True); reported_url = url_now
        elif url_now:
            report_controller(url_now)
    time.sleep(5)

# 8. stop everything we started, leave an audit trail, and let the run finish
print(f"[SHUTDOWN] reason={reason}", flush=True)
print("[SHUTDOWN] gateway exited cleanly" if gateway_gone() else "[SHUTDOWN] gateway still answering after 150s - killing", flush=True)
subprocess.run("pkill -f 'ngrok|uvicorn|gpu_inference|fish-speech|fish_speech|tools/api_server' || true", shell=True)
time.sleep(3)
AUDIT.write_text(
    f"reason: {reason}\ntime_utc: {time.strftime('%F %T', time.gmtime())}\n\n"
    f"--- nvidia-smi ---\n{sh('nvidia-smi --query-gpu=name,memory.used,utilization.gpu --format=csv')}\n"
    f"--- leftover processes (should be empty) ---\n{sh('ps -eo pid,cmd | grep -E \"ngrok|uvicorn|gpu_inference|fish\" | grep -v grep')}\n",
    encoding="utf-8")
print(AUDIT.read_text(), flush=True)
if os.getenv("EYAD_HARD_EXIT") == "1":     # interactive notebooks only: also kill the kernel process
    os._exit(0)
print("[DONE] cell finished - in a pushed run the session now ends and the GPU is released.")
