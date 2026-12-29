"""Make several reads at once in the async client. The sync client, generated from it, makes them in
turn: see `scripts/generate_sync.py`."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar, cast

import anyio

AT_ONCE = 6
"""How many reads run together, which leaves room for the client's other requests."""

_Item = TypeVar("_Item")
_Found = TypeVar("_Found")


async def in_parallel(
    work: Callable[[_Item], Awaitable[_Found]], items: Sequence[_Item]
) -> list[_Found]:
    """Do the same work for each item, a few at a time, and give what each found, in order.

    If any fails, the rest stop, and that error is raised by itself, as it would be in turn.
    """
    found: list[Any] = [None] * len(items)
    failed: list[Exception] = []
    limiter = anyio.CapacityLimiter(AT_ONCE)

    async with anyio.create_task_group() as group:

        async def do(position: int, item: _Item) -> None:
            async with limiter:
                try:
                    found[position] = await work(item)
                except Exception as error:
                    failed.append(error)
                    group.cancel_scope.cancel()

        for position, item in enumerate(items):
            group.start_soon(do, position, item)
    if failed:
        raise failed[0]
    return cast(list[_Found], found)
