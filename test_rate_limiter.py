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


def test_nested_acquire_in_same_task_does_not_deadlock():
    """Regression: a nested acquire from the same task must not deadlock.

    ``asyncio.Lock`` is not reentrant, so acquiring the limiter while the
    current task already holds its lock would hang forever. ``wait_for``
    turns that hang into an explicit failure instead of a frozen test run.
    """
    limiter = AsyncRateLimiter(max_weight_per_min=100, safety_margin=0.9)
    limiter.safety_limit = 10

    async def nested_reserve():
        await limiter.acquire(1)  # nested acquire while lock already held

    async def run():
        async with limiter._lock:
            await nested_reserve()

    asyncio.run(asyncio.wait_for(run(), timeout=2))

    assert limiter.current_used == 1
    assert len(limiter._history) == 1
