"""Fixed-window in-memory rate limiter, keyed per identity.

Single-process only: replicas each get their own window. Good enough until
the Redis-backed limiter arrives with the job queue (Phase 6).
"""

import threading
import time

WINDOW_SECONDS = 60


class FixedWindowLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, int]] = {}
        self._newest = 0

    def allow(self, identity: str, limit: int) -> bool:
        current = int(time.time()) // WINDOW_SECONDS
        with self._lock:
            if current != self._newest:
                # Identities include caller-supplied usernames, so drop old ones.
                self._windows = {k: v for k, v in self._windows.items() if v[0] == current}
                self._newest = current
            window, count = self._windows.get(identity, (current, 0))
            if window != current:
                window, count = current, 0
            if count >= limit:
                self._windows[identity] = (window, count)
                return False
            self._windows[identity] = (window, count + 1)
            return True

    def reset(self) -> None:
        with self._lock:
            self._windows.clear()

    def refund(self, identity: str) -> None:
        with self._lock:
            if identity in self._windows:
                window, count = self._windows[identity]
                self._windows[identity] = (window, max(count - 1, 0))


limiter = FixedWindowLimiter()
