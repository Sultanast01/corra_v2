"""Tools that stop one slow or broken dependency from taking the whole app down."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Callable, TypeVar

T = TypeVar("T")
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="corra-io")


class CircuitOpenError(Exception):
    """Raised instantly while the circuit is open, without calling the dependency."""


class CallTimeoutError(Exception):
    """The dependency didn't answer in time."""


def call_with_timeout(fn: Callable[[], T], seconds: float) -> T:
    """Run fn in a worker thread and give up waiting after `seconds`."""
    future = _pool.submit(fn)
    try:
        return future.result(timeout=seconds)
    except FutureTimeout as exc:
        raise CallTimeoutError(f"no answer within {seconds}s") from exc


class CircuitBreaker:
    """After `failures` errors in a row, stop calling for `cooldown` seconds (fail fast),
    then allow one trial call. Success closes the circuit again."""

    def __init__(self, failures: int = 5, cooldown: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.max_failures = failures
        self.cooldown = cooldown
        self.clock = clock
        self.failure_count = 0
        self.opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if self.clock() - self.opened_at >= self.cooldown else "open"

    def call(self, fn: Callable[[], T]) -> T:
        with self._lock:
            if self.state == "open":
                raise CircuitOpenError("dependency unavailable; failing fast")
        try:
            result = fn()
        except Exception:
            with self._lock:
                self.failure_count += 1
                if self.state == "half-open" or self.failure_count >= self.max_failures:
                    self.opened_at = self.clock()
            raise
        with self._lock:
            self.failure_count = 0
            self.opened_at = None
        return result


class RateLimiter:
    """Allows `limit` hits per `window` seconds per key (e.g. per phone number + IP).
    Kept in memory: fine for one server; use Redis when running several."""

    def __init__(self, limit: int, window: float, clock: Callable[[], float] = time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._hits: dict[str, tuple[float, int]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            start, count = self._hits.get(key, (now, 0))
            if now - start >= self.window:
                start, count = now, 0
            count += 1
            self._hits[key] = (start, count)
            if len(self._hits) > 50_000:
                self._hits = {k: v for k, v in self._hits.items() if now - v[0] < self.window}
            return count <= self.limit

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)
