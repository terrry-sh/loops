"""Join owned async tasks and blocking operations before completing cancellation."""

import asyncio
from collections.abc import Callable
from threading import Event


async def join_owned[T](
    worker: asyncio.Task[T], on_cancel: Callable[[], None] | None = None
) -> T:
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        if on_cancel is not None:
            on_cancel()
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise


async def run_owned[T](operation: Callable[[Event], T]) -> T:
    cancelled = Event()
    worker = asyncio.create_task(asyncio.to_thread(operation, cancelled))
    return await join_owned(worker, cancelled.set)
