"""Run the reporter block exactly as it sits in KAGGLE_START.py, against a loopback fake controller.

  python controller/manual_checks/check_kaggle_start_report.py     (stdlib only, ~4 s)
"""
import io, json, os, pathlib, sys, threading, time, urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
SRC = (HERE.parents[1] / "EYAD-TTS-3.1-patched" / "KAGGLE_START.py").read_text(encoding="utf-8")
START = SRC.index("# --- publish the tunnel address to the Controller")
END = SRC.index('gateway=start("gateway"')
BLOCK = SRC[START:END]
assert "def report_gateway" in BLOCK and "_report_heartbeat" in BLOCK

POSTS = []
STATUS = [200]


class Ctrl(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode()
        POSTS.append({"path": self.path, "key": self.headers.get("X-Key"),
                      "ctype": self.headers.get("Content-Type"), "body": json.loads(body or "{}")})
        self.send_response(STATUS[0]); self.send_header("Content-Length", "2"); self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Ctrl)
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{srv.server_address[1]}"
PUBLIC = "https://abc-1-2-3-4.ngrok-free.app"


def run(env, seconds=0.0):
    ns = {"os": os, "json": json, "urllib": urllib, "threading": threading, "time": time,
          "public_url": PUBLIC, "_env": lambda name, default=None: env.get(name, default)}
    buf = io.StringIO()
    with redirect_stdout(buf):
        exec(compile(BLOCK, "KAGGLE_START.report", "exec"), ns)
        time.sleep(seconds)
    return buf.getvalue(), ns


fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  {extra}"))
    if not cond:
        fails.append(name)


POSTS.clear(); os.environ.pop("CONTROLLER_REPORT_SECONDS", None)
out, _ = run({})
check("skip prints one line and posts nothing",
      POSTS == [] and out.count("[REPORT]") == 1 and "off: CONTROLLER_URL and/or CONTROLLER_KEY not set" in out, out)

POSTS.clear(); os.environ["CONTROLLER_REPORT_SECONDS"] = "1"
out, ns = run({"CONTROLLER_URL": URL + "/", "CONTROLLER_KEY": "k" * 32}, seconds=2.6)
check("success line names the public url",
      f"[REPORT] controller accepted gateway_url={PUBLIC} (the permanent link now points here)" in out, out)
check("posted to /api/report with the key and the json body",
      len(POSTS) >= 3 and all(p["path"] == "/api/report" and p["key"] == "k" * 32 for p in POSTS)
      and POSTS[0]["body"] == {"gateway_url": PUBLIC, "job": "ready"}
      and POSTS[-1]["body"]["job"] == "alive", POSTS)
check("heartbeat keeps repeating (>=3 posts in 2.6 s at 1 s cadence)", len(POSTS) >= 3, len(POSTS))

POSTS.clear(); STATUS[0] = 401
out, _ = run({"CONTROLLER_URL": URL, "CONTROLLER_KEY": "k" * 32}, seconds=1.2)
check("HTTP error is a warning, not a crash", "warn: controller answered HTTP 401" in out, out)

STATUS[0] = 200
out, _ = run({"CONTROLLER_URL": "http://127.0.0.1:1", "CONTROLLER_KEY": "k" * 32})
check("unreachable controller is a warning, not a crash",
      "warn: controller unreachable" in out and "retrying every 1s" in out, out)
os.environ.pop("CONTROLLER_REPORT_SECONDS", None)

print("\nFAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
