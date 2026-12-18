"""Pure controller logic (stdlib only, no network) - injected callables make it unit-testable."""
import asyncio
import re
import secrets
import time
import threading
from collections import defaultdict, deque
from urllib.parse import urlsplit

ACTIVE = {"running", "queued", "new", "starting"}
STOPPING = {"cancelrequested"}                # transient: Kaggle is tearing the run down right now
DONE = {"complete", "error", "cancelled", "failed", "cancelacknowledged"}   # a session of ours is NOT running -> safe to start one


def same_key(supplied, expected) -> bool:
    """Constant-time compare that never raises on non-ASCII input; an empty expected key always fails."""
    if not expected:
        return False
    return secrets.compare_digest((supplied or "").encode("utf-8"), expected.encode("utf-8"))


def parse_kernel_status(text: str, rc: int = 0) -> str:
    """`kaggle kernels status owner/slug` -> running | queued | complete | error | cancelrequested | missing | unknown."""
    text = text or ""
    m = re.search(r'has status\s+"?(?:KernelWorkerStatus\.)?([A-Za-z_]+)"?', text, re.I) if rc == 0 else None
    if m:
        return m.group(1).replace("_", "").lower()
    if re.search(r"404|not\s*found|does not exist", text, re.I):
        return "missing"                                  # kernel never pushed yet
    return "unknown"                                      # auth / network / format problem -> never push blindly


def classify(kstatus: str) -> str:
    if kstatus in ACTIVE:
        return "active"
    if kstatus in STOPPING:
        return "stopping"
    if kstatus in DONE or kstatus == "missing":
        return "done"
    return "unknown"


class Controller:
    def __init__(self, probe, kernel_status, push, clock=time.monotonic, push_cooldown: float = 180.0):
        self._probe, self._kernel_status, self._push = probe, kernel_status, push
        self._clock, self._cooldown = clock, push_cooldown
        self._lock = asyncio.Lock()                       # one start at a time: no double Kaggle run (it would burn quota)
        self._last_push = float("-inf")

    async def snapshot(self) -> dict:
        pr = await self._probe()
        if pr and pr.get("ready"):
            return {"state": "ready", "kernel": None, "gateway": pr}
        ks = await self._kernel_status()
        if pr:
            return {"state": "starting", "kernel": ks, "gateway": pr}      # tunnel + gateway up, models still loading
        kind = classify(ks)
        state = {"active": "starting", "stopping": "stopping", "done": "down"}.get(kind, "unknown")
        return {"state": state, "kernel": ks, "gateway": None}

    async def ensure_up(self) -> dict:
        async with self._lock:
            snap = await self.snapshot()
            if snap["state"] != "down":
                return {**snap, "action": "none"}
            if self._clock() - self._last_push < self._cooldown:
                return {**snap, "state": "starting", "action": "push_cooldown"}
            await self._push()
            self._last_push = self._clock()
            return {**snap, "state": "starting", "action": "pushed"}


# --- the kernel's report: the permanent link lives on the controller, the tunnel URL is an implementation detail ---
REPORT_MAX_AGE = 600.0          # seconds a report stays trusted; older than this the session is treated as offline


def valid_gateway_url(value) -> bool:
    """Accept only a plain http(s) address with a host. http is tolerated for loopback so tests can use it."""
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v or len(v) > 300:
        return False
    try:
        parts = urlsplit(v)
    except ValueError:
        return False
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return False
    if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        return False                      # a public http address cannot serve the studio (audio_url would be mixed content)
    if parts.username or parts.password or parts.query or parts.fragment:
        return False
    return True


class GatewayReport:
    """Last address reported by the Kaggle kernel. Memory only: the free host sleeps and loses it, the
    kernel's 60 s heartbeat is what puts it back."""
    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._url, self._at, self._job = None, None, None

    def set(self, url: str, job: str | None = None) -> None:
        with self._lock:
            self._url, self._at, self._job = url.rstrip("/"), self._clock(), job

    def get(self) -> dict:
        with self._lock:
            return {"url": self._url, "at": self._at, "job": self._job}


def effective_gateway(report: dict | None, env_url: str, now: float | None = None,
                      max_age: float = REPORT_MAX_AGE) -> dict:
    """Which URL the controller should use right now, and why.

    A fresh report wins over the static GATEWAY_URL. A stale report means the kernel stopped reporting, so the
    session is treated as offline instead of sending the browser to a dead tunnel.
    """
    now = time.time() if now is None else now
    report = report or {}
    url, at = report.get("url"), report.get("at")
    if url and at is not None:
        age = max(0.0, now - at)
        if age < max_age:
            return {"url": url, "source": "report", "age_seconds": round(age, 1), "stale": False, "offline": False}
        return {"url": env_url, "source": "env", "age_seconds": round(age, 1), "stale": True, "offline": True}
    return {"url": env_url, "source": "env", "age_seconds": None, "stale": False, "offline": False}


class FailureLimiter:
    """Thread-safe five-failure lockout per key over a rolling ten-minute window."""
    def __init__(self, clock=time.monotonic, limit=5, window=600):
        self.clock, self.limit, self.window = clock, limit, window
        self.lock, self.events = threading.Lock(), defaultdict(deque)

    def failed(self, key):
        now = self.clock()
        with self.lock:
            q = self.events[key]
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= self.limit:
                return max(1, int(self.window - (now - q[0]) + .999))
            if len(q) >= self.limit - 1:
                q.append(now)
                return max(1, int(self.window - (now - q[0]) + .999))
            q.append(now)
            return 0
