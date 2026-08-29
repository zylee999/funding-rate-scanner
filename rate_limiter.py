#!/usr/bin/env python3
"""
Async Token Bucket rate limiter for Binance API.
Prevents HTTP 429/418 by tracking weight consumption per minute.
"""
import asyncio
import logging
import time
from collections import deque

logger = logging.getLogger("rate_limiter")


class _ReentrantLock:
    """Reentrant wrapper around asyncio.Lock.

    ``asyncio.Lock`` is NOT reentrant: if the task that already holds the lock
    awaits a nested acquisition of the same lock (directly or transitively),
    it deadlocks forever with no timeout. This wrapper tracks the owning task
    and a recursion depth so nested ``acquire``/``release`` pairs from the same
    task are no-ops instead of deadlocking.
    """

    def __init__(self):
        self._lock = asyncio.Lock()
        self._owner = None
        self._depth = 0

    async def acquire(self):
        task = asyncio.current_task()
        if self._owner is task:
            self._depth += 1
            return
        await self._lock.acquire()
        self._owner = task
        self._depth = 1

    def release(self):
        task = asyncio.current_task()
        if self._owner is not task:
            raise RuntimeError("releasing a lock not owned by this task")
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.release()


class AsyncRateLimiter:
    """
    Token bucket rate limiter with safety margin.
    
    Binance limits: 1200 weight per minute for most endpoints.
    We use 90% safety margin (1080/min) to never hit the limit.
    """

    def __init__(self, max_weight_per_min: int = 1200, safety_margin: float = 0.90):
        self.max_weight = max_weight_per_min
        self.safety_limit = int(max_weight_per_min * safety_margin)
        self.current_used: int = 0
        self._lock = _ReentrantLock()
        self._history: deque[tuple[float, int]] = deque()

    async def acquire(self, weight: int = 1):
        """
        Wait if needed to stay under rate limit, then reserve weight.
        
        Args:
            weight: API weight cost of this request.
                    Common values: ticker=2, OI=1, exchangeInfo=10, order=1
        """
        while True:
            async with self._lock:
                now = time.time()

                # Remove entries older than 60 seconds
                while self._history and self._history[0][0] < now - 60:
                    _, released = self._history.popleft()
                    self.current_used = max(0, self.current_used - released)

                if self.current_used + weight <= self.safety_limit:
                    self._history.append((now, weight))
                    self.current_used += weight
                    return

                # Calculate how long until the oldest entry expires.
                if self._history:
                    wait_time = 60 - (now - self._history[0][0]) + 0.1
                    wait_time = max(0.1, wait_time)
                else:
                    wait_time = 1.0

            logger.warning(
                f"Rate limit: {self.current_used}/{self.safety_limit} used, "
                f"need {weight}, waiting {wait_time:.1f}s"
            )
            await asyncio.sleep(wait_time)

    async def update_from_header(self, headers: dict):
        """Sync local counter with Binance's X-MBX-USED-WEIGHT-1M header."""
        async with self._lock:
            server_weight = headers.get(
                "X-MBX-USED-WEIGHT-1M",
                headers.get("x-mbx-used-weight-1m", "")
            )
            if server_weight:
                try:
                    self.current_used = int(server_weight)
                except (ValueError, TypeError):
                    pass

    @property
    def available(self) -> int:
        return max(0, self.safety_limit - self.current_used)


# Singleton instance for shared use
_default_limiter: AsyncRateLimiter | None = None


def get_limiter(
    max_weight: int = 1200, safety_margin: float = 0.90
) -> AsyncRateLimiter:
    """Get or create the default rate limiter singleton."""
    global _default_limiter
    if _default_limiter is None:
        _default_limiter = AsyncRateLimiter(max_weight, safety_margin)
    return _default_limiter
