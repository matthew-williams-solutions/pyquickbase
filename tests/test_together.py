"""Reads made several at once, for the async client."""

import anyio
import pytest

from pyquickbase._together import AT_ONCE, in_parallel

pytestmark = pytest.mark.anyio


async def test_what_each_found_is_in_order_and_few_run_at_once() -> None:
    running = most = 0

    async def work(item: int) -> int:
        nonlocal running, most
        running += 1
        most = max(most, running)
        for _ in range(20 - item):  # later ones finish first
            await anyio.lowlevel.checkpoint()
        running -= 1
        return item * 2

    assert await in_parallel(work, range(20)) == [item * 2 for item in range(20)]
    assert most == AT_ONCE
    assert await in_parallel(work, []) == []


async def test_a_failure_is_raised_by_itself_and_stops_the_rest() -> None:
    finished: list[int] = []

    async def work(item: int) -> None:
        if item == 1:
            raise LookupError("no table 1")
        await anyio.sleep(5)
        finished.append(item)

    # As many as run at once, as trio starts them in any order.
    with anyio.fail_after(2), pytest.raises(LookupError, match="no table 1"):
        await in_parallel(work, range(AT_ONCE))
    assert finished == []
