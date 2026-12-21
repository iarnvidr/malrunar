"""Small in-memory rate limiter (token buckets) for the gateway. Stdlib only."""
import time


class RateLimiter:
    """`rate_per_min` sustained, `burst` at once, per key. Bounded memory: the oldest idle keys are dropped."""

    def __init__(self, rate_per_min, burst, max_keys=4096, clock=time.monotonic):
        self.rate = rate_per_min / 60.0
        self.burst = float(burst)
        self.max_keys = max_keys
        self.clock = clock
        self.buckets = {}

    def allow(self, key, cost=1.0):
        """Returns (allowed, retry_after_seconds)."""
        now = self.clock()
        tokens, stamp = self.buckets.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - stamp) * self.rate)
        if tokens >= cost:
            self._store(key, tokens - cost, now)
            return True, 0.0
        self._store(key, tokens, now)
        return False, (cost - tokens) / self.rate if self.rate > 0 else 60.0

    def _store(self, key, tokens, now):
        self.buckets.pop(key, None)       # re-insert last: dict order doubles as least-recently-used order
        self.buckets[key] = (tokens, now)
        while len(self.buckets) > self.max_keys:
            self.buckets.pop(next(iter(self.buckets)))
