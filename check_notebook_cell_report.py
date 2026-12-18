"""Exercise the launcher cell's reporting: the two helpers and the keep-alive loop exactly as written in the file.

  python controller/manual_checks/check_notebook_cell_report.py      (needs requests; ~1 s)
"""
import io, json, pathlib, sys, threading, types
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests

HERE = pathlib.Path(__file__).resolve().parent
CELL = (HERE.parents[1] / "notebook" / "EYAD_NOTEBOOK_CELL.py").read_text(encoding="utf-8")

HELPERS = CELL[CELL.index("def current_public_url():"):CELL.index('if not (CONTROLLER_URL and CONTROLLER_KEY):\n    print("[REPORT] off')]
LOOP = CELL[CELL.index("reason, fails, last_check, reported_url"):CELL.index("# 8. stop everything we started")]

POSTS = []


class Ctrl(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        POSTS.append({"path": self.path, "key": self.headers.get("X-Key"), "body": json.loads(self.rfile.read(n))})
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


ctrl = ThreadingHTTPServer(("127.0.0.1", 0), Ctrl)
threading.Thread(target=ctrl.serve_forever, daemon=True).start()
CTRL_URL = f"http://127.0.0.1:{ctrl.server_address[1]}"

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  {extra}"))
    if not cond:
        fails.append(name)


def ns(**kw):
    d = {"requests": requests, "CONTROLLER_URL": CTRL_URL, "CONTROLLER_KEY": "k" * 32,
         "NGROK_DOMAIN": "abc.ngrok-free.dev", "print": print}
    d.update(kw)
    return d


# --- helper: which URL does the cell consider live? -------------------------------------------------
n = ns()
exec(compile(HELPERS, "cell.helpers", "exec"), n)
check("no ngrok API + a reserved domain -> that domain", n["current_public_url"]() == "https://abc.ngrok-free.dev",
      n["current_public_url"]())
n2 = ns(NGROK_DOMAIN="rd_3n4v3kqelf8ncwkbazjwttv0lps")
exec(compile(HELPERS, "cell.helpers", "exec"), n2)
check("an ngrok domain id is not a URL -> None (nothing to report)", n2["current_public_url"]() is None, n2["current_public_url"]())


class Agent(BaseHTTPRequestHandler):          # stands in for the ngrok agent's local API on :4040
    def do_GET(self):
        body = json.dumps({"tunnels": [{"public_url": "https://random-9-9-9-9.ngrok-free.app"}]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def log_message(self, *a):
        pass


try:
    agent = ThreadingHTTPServer(("127.0.0.1", 4040), Agent)
    threading.Thread(target=agent.serve_forever, daemon=True).start()
    n3 = ns(NGROK_DOMAIN="rd_3n4v3kqelf8ncwkbazjwttv0lps")
    exec(compile(HELPERS, "cell.helpers", "exec"), n3)
    check("the agent's own :4040 report wins (a random free-plan URL is still reportable)",
          n3["current_public_url"]() == "https://random-9-9-9-9.ngrok-free.app", n3["current_public_url"]())
    agent.shutdown()
except OSError as e:
    print("SKIP :4040 case - port busy:", e)

# --- helper: the POST itself ------------------------------------------------------------------------
POSTS.clear()
n4 = ns()
exec(compile(HELPERS, "cell.helpers", "exec"), n4)
check("report_controller posts the url with the key", n4["report_controller"]("https://a.ngrok-free.app", job="ready")
      and POSTS == [{"path": "/api/report", "key": "k" * 32,
                     "body": {"gateway_url": "https://a.ngrok-free.app", "job": "ready"}}], POSTS)
n5 = ns(CONTROLLER_URL="", CONTROLLER_KEY="")
exec(compile(HELPERS, "cell.helpers", "exec"), n5)
check("no controller configured -> False, no exception", n5["report_controller"]("https://a.ngrok-free.app") is False)

# --- the keep-alive loop, with a fake clock and a stub gateway ---------------------------------------
POSTS.clear()
clock = [1000.0]


def tick_time():
    clock[0] += 61.0
    return clock[0]


class FakeTime:
    time = staticmethod(tick_time)
    sleep = staticmethod(lambda s: None)
    gmtime = staticmethod(__import__("time").gmtime)
    strftime = staticmethod(__import__("time").strftime)


urls = ["https://first.ngrok-free.app", "https://first.ngrok-free.app",
        "https://second.ngrok-free.app", "https://second.ngrok-free.app",
        "https://second.ngrok-free.app", "https://second.ngrok-free.app"]
state = {"i": 0, "health": 0}


def cur_url():
    u = urls[min(state["i"], len(urls) - 1)]
    state["i"] += 1
    return u


def gw_health():
    state["health"] += 1
    if state["health"] > 20:
        raise RuntimeError("loop did not end - harness guard")      # never let a bug hang the run
    return 200 if state["health"] <= 3 else None                     # gateway dies after the 3rd tick


loop_ns = {"json": json, "os": types.SimpleNamespace(environ={"IDLE_TIMEOUT_SECONDS": "300"}, getenv=lambda *a, **k: None),
           "time": FakeTime, "requests": requests, "print": print,
           "FLAG": types.SimpleNamespace(exists=lambda: False),
           "gateway_health": gw_health, "ngrok_alive": lambda: True, "start_ngrok": lambda: None,
           "current_public_url": cur_url, "report_controller": n4["report_controller"],
           "CONTROLLER_URL": CTRL_URL, "CONTROLLER_KEY": "k" * 32, "NGROK_DOMAIN": "abc.ngrok-free.dev"}
buf = io.StringIO()
with redirect_stdout(buf):
    exec(compile(LOOP, "cell.loop", "exec"), loop_ns)
out = buf.getvalue()
check("loop ends by itself after 3 dead-gateway ticks (harness sanity)", loop_ns["reason"] == "gateway_dead", out)
check("every tick up to the break heartbeats the controller (5 ticks before reason is set -> 5 posts)", len(POSTS) == 5, POSTS)
check("a changed URL is announced once, an unchanged one stays silent",
      out.count("[REPORT] gateway_url=https://first.ngrok-free.app -> controller") == 1
      and out.count("[REPORT] gateway_url=https://second.ngrok-free.app -> controller") == 1, out)
check("a new url is posted as ready, the same url as a silent alive heartbeat",
      [p["body"]["job"] for p in POSTS] == ["ready", "alive", "ready", "alive", "alive"], POSTS)
check("the body always carries the live url", [p["body"]["gateway_url"] for p in POSTS] ==
      ["https://first.ngrok-free.app", "https://first.ngrok-free.app"] + ["https://second.ngrok-free.app"] * 3, POSTS)

print("\nFAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
