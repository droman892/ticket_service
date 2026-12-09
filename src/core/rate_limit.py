"""A small in-memory fixed-window rate limiter.

Each key (a client IP, a username, an email address, an admin's id) gets a
window that starts at its first request and lasts `window_seconds`. Up to
`limit` requests in that window are allowed, and the rest are refused until
it ends. A refused request is not counted, so hammering a limited key does
not push its window further out.

Fixed rather than sliding, because it needs one timestamp and one counter
per key, and a sliding log would need up to `limit` timestamps. The cost is
that a client can fit up to twice the limit around the moment one window
ends and the next begins. For limits meant to stop guessing in the
thousands, that is accepted.

Counters live in this process only, so they reset on restart, and two
processes would each allow the full limit. That fits the single Render
instance (ADR 0005). Scaling out would need a shared store such as Redis.
"""

import hashlib
import math
import re
import threading
import time
from collections.abc import Callable
from typing import NamedTuple

Clock = Callable[[], float]

# Far more keys than a small team creates in one window. A full limiter was
# measured at about 9 MB, so all six full at once stay near 55 MB of the
# 512 MB instance.
DEFAULT_MAX_KEYS = 50_000

_UNITS = {"s": 1, "m": 60, "h": 3600}
_RATE_LIMIT = re.compile(r"(\d+)/(\d+)([smh])")


class RateLimit(NamedTuple):
    limit: int
    window_seconds: float


def parse_rate_limit(text: str) -> RateLimit:
    """Read a limit written as COUNT/WINDOW, such as "10/1m" (10 per
    minute), "10/15m" or "5/1h". Both numbers must be at least 1."""
    match = _RATE_LIMIT.fullmatch(text)
    if match is None or int(match[1]) < 1 or int(match[2]) < 1:
        raise ValueError('must be COUNT/WINDOW with a window in s, m or h, for example "10/1m" or "5/1h"')
    return RateLimit(int(match[1]), int(match[2]) * _UNITS[match[3]])


def _digest(key: str) -> bytes:
    # A fixed 16 bytes per entry however long the submitted username or
    # email was, and the raw value is never kept in memory.
    return hashlib.blake2b(key.encode("utf-8"), digest_size=16).digest()


class FixedWindowLimiter:
    def __init__(self, rate: RateLimit, *, clock: Clock = time.monotonic, max_keys: int = DEFAULT_MAX_KEYS) -> None:
        self.rate = rate
        self._clock = clock
        self._max_keys = max_keys
        # Windows still under the limit: key -> (window start, requests
        # counted). A key is inserted only when its window starts, and every
        # window is the same length, so insertion order is also expiry
        # order. Expired keys are always at the front.
        self._open: dict[bytes, tuple[float, int]] = {}
        # Windows that have reached the limit: key -> window start, in the
        # order they filled up. They are kept apart so a full table can drop
        # an open window in constant time and never drops a full one.
        # Otherwise a flood of made-up keys could push a victim's full
        # window out and reset its count. Fill order is not quite start
        # order, so an expired entry can wait behind a live one for up to
        # one more window. A lookup checks its own expiry, so it only takes
        # space meanwhile.
        self._full: dict[bytes, float] = {}
        # Every call already runs without an await on the event loop, which
        # makes it atomic there. The lock keeps it correct if a caller ever
        # runs it from a worker thread.
        self._lock = threading.Lock()

    def hit(self, key: str) -> int | None:
        """Count one request for this key. Returns None if it is allowed, or
        the whole seconds (at least 1) until it may be retried if it is
        refused."""
        digest = _digest(key)
        with self._lock:
            now = self._clock()
            self._evict_expired(now)
            full_since = self._full.get(digest)
            if full_since is not None:
                if full_since + self.rate.window_seconds > now:
                    return self._seconds_left(full_since, now)
                del self._full[digest]

            entry = self._open.get(digest)
            if entry is None:
                if len(self) >= self._max_keys:
                    if not self._open:
                        # Every window is at its limit. Failing closed
                        # refuses new clients until one ends, which is
                        # better than resetting a count under attack.
                        return self._seconds_left(next(iter(self._full.values())), now)
                    # The open window closest to ending gives up the least.
                    del self._open[next(iter(self._open))]
                entry = (now, 0)

            start, count = entry[0], entry[1] + 1
            if count >= self.rate.limit:
                self._open.pop(digest, None)
                self._full[digest] = start
            else:
                self._open[digest] = (start, count)
            return None

    def clear(self, key: str) -> None:
        """Forget one key's count, so its next request starts a new window."""
        digest = _digest(key)
        with self._lock:
            self._open.pop(digest, None)
            self._full.pop(digest, None)

    def reset(self) -> None:
        with self._lock:
            self._open.clear()
            self._full.clear()

    def __len__(self) -> int:
        return len(self._open) + len(self._full)

    def _seconds_left(self, start: float, now: float) -> int:
        return max(1, math.ceil(start + self.rate.window_seconds - now))

    def _evict_expired(self, now: float) -> None:
        window = self.rate.window_seconds
        while self._open:
            oldest = next(iter(self._open))
            if self._open[oldest][0] + window > now:
                break
            del self._open[oldest]
        while self._full:
            oldest = next(iter(self._full))
            if self._full[oldest] + window > now:
                break
            del self._full[oldest]
