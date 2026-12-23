import asyncio
from unittest import IsolatedAsyncioTestCase

import eppect as ep


class CapacityTest(IsolatedAsyncioTestCase):
    async def test_pool_reuses_and_releases_on_failure_and_interrupt(self):
        log = []

        def acquire():
            log.append("open")
            return object()

        resource = ep.acquire_release(
            ep.sync(acquire), lambda _, ex: ep.sync(lambda: log.append("close"))
        )

        @ep.gen
        def program():
            pool = yield from ep.Pool.make(resource, size=1)
            original = yield from pool.use(ep.succeed)
            self.assertEqual(
                (yield from pool.use(lambda _: ep.fail("bad")).result()), ep.Err("bad")
            )
            locked = ep.Deferred()
            holder = yield from pool.use(
                lambda item: locked.succeed(item).and_then(ep.sleep(30))
            ).fork()
            self.assertIs((yield from locked.wait()), original)
            self.assertEqual((yield from pool.available()), 0)
            waiting = yield from pool.use(ep.succeed).fork(start_immediately=True)
            yield from waiting.interrupt()
            yield from holder.interrupt()
            self.assertIs((yield from pool.use(ep.succeed)), original)
            self.assertEqual((yield from pool.available()), 1)
            return pool

        async with asyncio.timeout(3):
            closed = await ep.run_async(program.scoped())
            self.assertEqual(log, ["open", "close"])
            with self.assertRaisesRegex(RuntimeError, "closed"):
                await ep.run_async(closed.use(ep.succeed))

    async def test_pool_rolls_back_partial_construction(self):
        log = []

        @ep.gen
        def resource():
            if log:
                return (yield from ep.fail("cannot create"))
            yield from ep.acquire_release(
                ep.sync(lambda: log.append("first")),
                lambda _, ex: ep.sync(lambda: log.append("closed")),
            )
            return "first"

        @ep.gen
        def program():
            result = yield from ep.Pool.make(resource, size=2).result()
            self.assertEqual(result, ep.Err("cannot create"))
            self.assertEqual(log, ["first", "closed"])

        await ep.run_async(program.scoped())

    async def test_rolling_window_and_cancelled_waiter(self):
        @ep.gen
        def program():
            limiter = yield from ep.RateLimiter.make(3, interval=10)
            yield from limiter.take(2)
            yield from ep.testing.adjust(2)
            yield from limiter.take()
            cancelled = yield from limiter.take(3).fork(start_immediately=True)
            pending = yield from limiter.limit(ep.clock.monotonic(), cost=2).fork(
                start_immediately=True
            )
            yield from cancelled.interrupt()
            yield from ep.testing.adjust(7)
            self.assertIsNone(pending.poll())
            yield from ep.testing.adjust(1)
            self.assertEqual((yield from pending.join()), 10)
            last = yield from limiter.limit(ep.clock.monotonic()).fork(
                start_immediately=True
            )
            yield from ep.testing.adjust(2)
            self.assertEqual((yield from last.join()), 12)

        async with asyncio.timeout(3):
            await ep.testing.run_test_async(program)

    def test_invalid_cost_and_capacity(self):
        for interval in [0, -2, float("inf"), float("nan")]:
            with self.assertRaises(ValueError):
                ep.RateLimiter(2, interval)
        with self.assertRaises(ValueError):
            ep.RateLimiter(2, 1).take(3)
        with self.assertRaises(ValueError):
            ep.Pool.make(ep.succeed(1), size=0)
