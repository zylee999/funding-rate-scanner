import asyncio
import time

from rate_limiter import AsyncRateLimiter


def test_acquire_waits_and_retries_without_deadlock():
    limiter = AsyncRateLimiter(max_weight_per_min=10, safety_margin=0.9)
    limiter.safety_limit = 1
    limiter.current_used = 1
    limiter._history.append((time.time() - 59.8, 1))

    async def run():
        await asyncio.wait_for(limiter.acquire(1), timeout=2)

    asyncio.run(run())

    assert limiter.current_used == 1
    assert len(limiter._history) == 1


def test_acquire_allows_immediate_reserve():
    limiter = AsyncRateLimiter(max_weight_per_min=10, safety_margin=0.9)
    limiter.safety_limit = 2

    async def run():
        await limiter.acquire(1)

    asyncio.run(run())

    assert limiter.current_used == 1
    assert len(limiter._history) == 1
