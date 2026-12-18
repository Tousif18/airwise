
import asyncio
from pathlib import Path
import sys

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.cache import AsyncRequestCoalescer


@pytest.mark.asyncio
async def test_creator_cancellation_does_not_start_duplicate_task():
    coalescer = AsyncRequestCoalescer[str]()

    started = asyncio.Event()
    release = asyncio.Event()
    duplicate_started = asyncio.Event()
    calls = 0

    async def factory():
        nonlocal calls
        calls += 1

        if calls > 1:
            duplicate_started.set()

        started.set()
        await release.wait()
        return "shared-result"

    creator = asyncio.create_task(coalescer.run("same-key", factory))
    await started.wait()

    waiter = asyncio.create_task(coalescer.run("same-key", factory))
    await asyncio.sleep(0)

    creator.cancel()

    with pytest.raises(asyncio.CancelledError):
        await creator

    third = asyncio.create_task(coalescer.run("same-key", factory))

    try:
        # Give a duplicate factory an opportunity to start.
        try:
            await asyncio.wait_for(duplicate_started.wait(), timeout=0.1)
        except asyncio.TimeoutError:
            pass

        assert calls == 1, (
            "A new caller started duplicate work after the original "
            "coalescer creator was cancelled."
        )
    finally:
        release.set()

    assert await waiter == "shared-result"
    assert await third == "shared-result"

@pytest.mark.asyncio
async def test_shared_exception_propagates_and_later_request_can_retry():
    coalescer = AsyncRequestCoalescer[str]()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def failing_factory():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        raise RuntimeError("shared failure")

    first = asyncio.create_task(coalescer.run("retry-key", failing_factory))
    await started.wait()

    second = asyncio.create_task(coalescer.run("retry-key", failing_factory))
    await asyncio.sleep(0)

    release.set()

    results = await asyncio.gather(first, second, return_exceptions=True)

    assert calls == 1
    assert all(isinstance(result, RuntimeError) for result in results)

    async def successful_factory():
        nonlocal calls
        calls += 1
        return "recovered"

    result = await coalescer.run("retry-key", successful_factory)

    assert result == "recovered"
    assert calls == 2


@pytest.mark.asyncio
async def test_different_keys_execute_independently():
    coalescer = AsyncRequestCoalescer[str]()

    started = set()
    both_started = asyncio.Event()
    release = asyncio.Event()

    async def factory(key):
        started.add(key)

        if len(started) == 2:
            both_started.set()

        await release.wait()
        return key

    first = asyncio.create_task(
        coalescer.run("key-one", lambda: factory("key-one"))
    )
    second = asyncio.create_task(
        coalescer.run("key-two", lambda: factory("key-two"))
    )

    try:
        await asyncio.wait_for(both_started.wait(), timeout=1)
    finally:
        release.set()

    assert await first == "key-one"
    assert await second == "key-two"
    assert started == {"key-one", "key-two"}
