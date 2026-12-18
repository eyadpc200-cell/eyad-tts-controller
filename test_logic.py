"""Controller logic checks - stdlib only.   python test_logic.py   (or pytest)"""
import asyncio
import sys
from logic import (Controller, classify, parse_kernel_status, same_key, FailureLimiter,
                   GatewayReport, effective_gateway, valid_gateway_url)


def test_parse_status():
    assert parse_kernel_status('user/x has status "KernelWorkerStatus.RUNNING"') == "running"
    assert parse_kernel_status('user/x has status "complete"') == "complete"
    assert parse_kernel_status('user/x has status "CANCEL_REQUESTED"') == "cancelrequested"
    assert parse_kernel_status("404 Client Error: Not Found", rc=1) == "missing"
    assert parse_kernel_status("HTTP status code 401 unauthorized", rc=1) == "unknown"     # never mistaken for a state
    assert parse_kernel_status("", rc=0) == "unknown"


def test_classify():
    assert [classify(x) for x in ("running", "queued", "cancelrequested", "complete", "error", "missing", "weird")] == \
           ["active", "active", "stopping", "done", "done", "done", "unknown"]


def test_same_key():
    assert same_key("a" * 30, "a" * 30) and not same_key("b" * 30, "a" * 30) and not same_key("é", "a") and not same_key("", "")


def make(probe_val, ks, pushes):
    async def probe(): return probe_val
    async def kstatus(): return ks
    async def push(): pushes.append(1); await asyncio.sleep(0.05)
    return Controller(probe, kstatus, push)


def test_concurrent_wakes_push_once():
    pushes = []
    c = make(None, "complete", pushes)
    async def go(): return await asyncio.gather(*[c.ensure_up() for _ in range(10)])
    res = asyncio.run(go())
    assert len(pushes) == 1 and sorted(r["action"] for r in res).count("pushed") == 1 and all(r["state"] == "starting" for r in res)


def test_no_push_when_running_queued_ready_or_unknown():
    for ks, probe_val, state in [("running", None, "starting"), ("queued", None, "starting"),
                                 ("complete", {"ready": True}, "ready"), ("unknown", None, "unknown"),
                                 ("cancelrequested", None, "stopping")]:
        pushes = []
        r = asyncio.run(make(probe_val, ks, pushes).ensure_up())
        assert not pushes and r["state"] == state, (ks, r)


def test_first_ever_run_pushes_and_cooldown_blocks_repeat():
    pushes = []
    c = make(None, "missing", pushes)
    async def go():
        a = await c.ensure_up(); b = await c.ensure_up(); return a, b
    a, b = asyncio.run(go())
    assert a["action"] == "pushed" and b["action"] == "push_cooldown" and len(pushes) == 1


def test_gateway_up_but_model_loading_is_starting():
    r = asyncio.run(make({"ready": False}, "running", []).snapshot())
    assert r["state"] == "starting"

def test_controller_failure_limiter_and_expiry():
    now = [1000.0]
    limiter = FailureLimiter(clock=lambda: now[0])
    for _ in range(4):
        assert limiter.failed(("ip", "/api/status")) == 0
    assert limiter.failed(("ip", "/api/status")) == 600
    assert limiter.failed(("other-ip", "/api/status")) == 0
    now[0] += 600
    assert limiter.failed(("ip", "/api/status")) == 0


def test_valid_gateway_url():
    assert valid_gateway_url("https://abc-1-2-3.ngrok-free.app")
    assert valid_gateway_url("http://127.0.0.1:8000")
    for bad in ("", "ftp://x.example", "https://", "not a url", "https://u:p@x.example",
                "https://x.example/?a=1", "http://public.example.com", None, 123):
        assert not valid_gateway_url(bad), bad


def test_gateway_report_store():
    now = [500.0]
    store = GatewayReport(clock=lambda: now[0])
    assert store.get() == {"url": None, "at": None, "job": None}
    store.set("https://a.ngrok-free.app/", job="ready")
    assert store.get() == {"url": "https://a.ngrok-free.app", "at": 500.0, "job": "ready"}


def test_effective_gateway_prefers_a_fresh_report_over_the_env_var():
    now = 1_000_000.0
    env = "https://static.ngrok-free.app"
    fresh = effective_gateway({"url": "https://live.ngrok-free.app", "at": now - 5}, env, now=now)
    assert fresh == {"url": "https://live.ngrok-free.app", "source": "report", "age_seconds": 5.0,
                     "stale": False, "offline": False}
    edge = effective_gateway({"url": "https://live.ngrok-free.app", "at": now - 599}, env, now=now)
    assert edge["source"] == "report" and edge["url"] == "https://live.ngrok-free.app"
    stale = effective_gateway({"url": "https://live.ngrok-free.app", "at": now - 601}, env, now=now)
    assert stale == {"url": env, "source": "env", "age_seconds": 601.0, "stale": True, "offline": True}
    none = effective_gateway({}, env, now=now)
    assert none == {"url": env, "source": "env", "age_seconds": None, "stale": False, "offline": False}


if __name__ == "__main__":
    bad = 0
    for n, f in sorted(globals().items()):
        if n.startswith("test_"):
            try: f(); print("PASS", n)
            except Exception as e: bad += 1; print("FAIL", n, repr(e))
    sys.exit(bad)

