"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""

from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # e.g. "fallback-small"; None = no fallback
    "max_attempts": 3,  # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,  # per provider call
    "max_inflight": 7,  # gateway concurrency cap (C)
    "tenant_rate_per_s": 9.0,  # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 9,  # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,  # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(
    attempt: int, retry_after_s: float | None, rng: random.Random
) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. TODO: exponential backoff with full jitter, honour retry-after,
    and cap the delay so a retry never blows the TTFT SLO on its own.
    """
    base = 0.05  # s
    max_delay = 0.2  # s
    exp_cap = min(max_delay, base * (2 ** (attempt - 1)))

    delay = rng.uniform(0.0, exp_cap)

    if retry_after_s is not None:
        delay = max(delay, min(float(retry_after_s), max_delay))

    return delay


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying? TODO: decide and justify."""
    return status in {429, 500, 502, 503, 504}


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """TODO: closed -> open after N consecutive failures -> half-open after
    `reset_s` (let one probe through) -> closed on success / open on failure.
    The starter never opens, so every request keeps hammering a dead model."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_inflight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half-open"
                    self.probe_inflight = True
                    return True
                return False
            if not self.probe_inflight:
                self.probe_inflight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.failures = 0
                self.state = "closed"
                self.probe_inflight = False
            else:
                self.failures += 1
                if self.state == "half-open" or self.failures >= self.failure_threshold:
                    self.state = "open"
                    self.opened_at = now()
                    self.probe_inflight = False


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. The starter allows everything.
    TODO: refill `rate_per_s` tokens per second up to `burst`; take one per
    request; must be thread-safe (the gateway is multi-threaded)."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self.tokens = float(burst)
        self.last_t = now()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = max(0.0, t - self.last_t)
            self.last_t = t
            self.tokens = min(self.burst, self.tokens + elapsed * self.rate_per_s)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    TODO: shed on CONFIG["max_inflight"] and/or on latency."""
    if inflight >= CONFIG["max_inflight"]:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > 700 and inflight > 4:
        return True
    return False


def now() -> float:
    return time.monotonic()
