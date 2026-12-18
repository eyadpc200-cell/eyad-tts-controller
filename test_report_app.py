"""End-to-end checks for the permanent link: the Controller must prefer a fresh kernel report over GATEWAY_URL.

  python test_report_app.py          (needs fastapi + httpx, the same two packages the app itself needs)

No Kaggle, no Render, no tunnel: a loopback HTTP server plays the gateway and the kaggle CLI is stubbed.
"""
import json
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "k" * 32
SHUT = "s" * 32


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


DEAD = f"http://127.0.0.1:{_free_port()}"      # nothing listens here: the static fallback is a dead tunnel
os.environ.update({"GATEWAY_URL": DEAD, "KAGGLE_KERNEL": "user/eyad-tts-server",
                   "CONTROLLER_KEY": KEY, "SHUTDOWN_KEY": SHUT})

import app as app_module                        # noqa: E402  (env must be set before this import)
from fastapi.testclient import TestClient       # noqa: E402


class Gateway(BaseHTTPRequestHandler):
    """The smallest thing the controller's probe accepts as a ready gateway."""
    def do_GET(self):
        body = json.dumps({"status": "ok", "fish_speech": "ready", "gpu": "ready", "gateway": "ready",
                           "lifecycle": {"busy": False, "seconds_left": 240},
                           "gpu_devices": [{"index": 0, "name": "Tesla T4", "vram_allocated_mb": 0}],
                           "components": {"gpu": {"status": "ready"}}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
threading.Thread(target=server.serve_forever, daemon=True).start()
REPORTED = f"http://127.0.0.1:{server.server_address[1]}"


async def _kernel_running():
    return "running"                            # no kaggle CLI in this test


app_module.ctl._kernel_status = _kernel_running
client = TestClient(app_module.app)
H = {"X-Key": KEY}


def _forget_report():
    app_module.report_store._url = app_module.report_store._at = None


def test_no_report_uses_env_and_says_so():
    _forget_report()
    s = client.get("/api/status", headers=H).json()
    assert s["gateway_source"] == "env" and s["gateway_url"] == DEAD, s
    assert s["gateway_offline"] is False and s["ready"] is False


def test_report_requires_the_key_and_a_plain_url():
    assert client.post("/api/report", json={"gateway_url": REPORTED}).status_code == 401
    assert client.post("/api/report", json={"gateway_url": REPORTED}, headers={"X-Key": "wrong"}).status_code == 401
    for bad in ("ftp://x.example", "not a url", "", "https://", "https://user:pw@x.example",
                "http://public.example.com", "https://x.example/?a=1"):
        r = client.post("/api/report", json={"gateway_url": bad}, headers=H)
        assert r.status_code == 400, (bad, r.status_code)


def test_controller_prefers_a_fresh_report_over_the_env_var():
    """THE proof: identical request and identical GATEWAY_URL, only the kernel's report changes."""
    _forget_report()
    before = client.get("/api/status", headers=H).json()
    assert before["gateway_source"] == "env" and before["gateway_url"] == DEAD and before["ready"] is False

    r = client.post("/api/report", json={"gateway_url": REPORTED, "job": "ready"}, headers=H)
    assert r.status_code == 200 and r.json()["gateway_url"] == REPORTED, r.text

    after = client.get("/api/status", headers=H).json()
    assert after["gateway_source"] == "report", after
    assert after["gateway_url"] == REPORTED and after["gateway_url"] != before["gateway_url"]
    assert after["ready"] is True and after["gateway_latency_ms"] is not None
    assert after["gateway_reported_age_seconds"] is not None and after["gateway_reported_age_seconds"] < 60
    assert after["gateway_offline"] is False


def test_stale_report_is_offline_not_a_dead_link_and_the_next_heartbeat_recovers():
    client.post("/api/report", json={"gateway_url": REPORTED}, headers=H)
    app_module.report_store._at -= app_module.REPORT_MAX_AGE + 60      # 11 minutes of silence
    s = client.get("/api/status", headers=H).json()
    assert s["gateway_source"] == "env" and s["gateway_url"] == DEAD and s["gateway_offline"] is True, s
    assert s["ready"] is False
    assert "gateway_offline" in client.get("/").text                   # the landing page hides the studio button on it

    client.post("/api/report", json={"gateway_url": REPORTED, "job": "alive"}, headers=H)   # the heartbeat
    s2 = client.get("/api/status", headers=H).json()
    assert s2["gateway_source"] == "report" and s2["gateway_offline"] is False and s2["ready"] is True, s2


if __name__ == "__main__":
    bad = 0
    for n, f in sorted(globals().items()):
        if n.startswith("test_"):
            try:
                f(); print("PASS", n)
            except Exception as e:
                bad += 1; print("FAIL", n, repr(e))
    sys.exit(bad)
