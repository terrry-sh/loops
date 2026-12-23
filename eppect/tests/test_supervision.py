import asyncio
from unittest import IsolatedAsyncioTestCase

import eppect as ep


class SupervisionTest(IsolatedAsyncioTestCase):
    async def test_replacement_and_scope_wait_for_cleanup(self):
        events = []

        @ep.fn
        def worker(name, started):
            yield from started.succeed(None)
            yield from ep.sleep(30)

        def start(name, started):
            return worker(name, started).ensuring(
                ep.sleep(0).and_then(ep.sync(lambda: events.append(name)))
            )

        @ep.gen
        def program():
            group = yield from ep.FiberMap[str].make()
            first, second = ep.Deferred(), ep.Deferred()
            old = yield from group.run("agent", start("old", first))
            yield from first.wait()
            new = yield from group.run("agent", start("new", second))
            self.assertEqual(events, ["old"])
            self.assertTrue(old.poll().cause.has_interrupts_only)
            yield from second.wait()
            self.assertIs((yield from group.get("agent")), new)
            self.assertEqual((yield from group.size()), 1)
            return group

        async with asyncio.timeout(3):
            closed = await ep.run_async(program.scoped())
            self.assertEqual(events, ["old", "new"])
            self.assertEqual(await ep.run_async(closed.size()), 0)
            with self.assertRaisesRegex(RuntimeError, "closed"):
                await ep.run_async(closed.run("late", ep.succeed(0)))

    async def test_set_owns_repeated_forks_and_removes_finished_members(self):
        @ep.gen
        def program():
            group = yield from ep.FiberSet.make()
            gate = ep.Deferred()
            run = group.run(gate.wait())
            a = yield from run
            b = yield from run
            self.assertEqual((yield from group.size()), 2)
            yield from gate.succeed("done")
            yield from group.await_empty()
            self.assertEqual((yield from a.join()), "done")
            self.assertEqual((yield from b.join()), "done")
            failed = yield from group.run(ep.fail("failure"))
            self.assertEqual((yield from failed.join().result()), ep.Err("failure"))
            self.assertEqual((yield from group.size()), 0)
            yield from group.run(ep.sleep(30))
            yield from group.clear()
            self.assertEqual((yield from group.size()), 0)

        async with asyncio.timeout(3):
            await ep.run_async(program.scoped())

    async def test_child_releases_resources_before_map_removal(self):
        released = []

        @ep.gen
        def program():
            group = yield from ep.FiberMap[str].make()
            acquire = ep.acquire_release(
                ep.succeed(42), lambda value, _: ep.sync(lambda: released.append(value))
            )
            child = yield from group.run("resource", acquire)
            self.assertEqual((yield from child.join()), 42)
            self.assertEqual(released, [42])
            self.assertIsNone((yield from group.get("resource")))

        await ep.run_async(program.scoped())

    async def test_subscription_snapshot_updates_and_scoped_release(self):
        @ep.gen
        def program():
            value = yield from ep.SubscriptionRef.make(1)
            early = yield from value.subscribe()
            yield from value.update(lambda n: n + 1)
            late = yield from value.subscribe()
            yield from value.set(3)
            yield from value.update_effect(lambda n: ep.succeed(n + 1))
            self.assertEqual(
                (yield from value.modify_effect(lambda _: ep.fail("x")).result()),
                ep.Err("x"),
            )
            self.assertEqual((yield from value.changes().take(1).run_collect()), [4])
            self.assertEqual(
                (yield from ep.for_each(range(4), lambda _: early.take())), [1, 2, 3, 4]
            )
            self.assertEqual(
                (yield from ep.for_each(range(3), lambda _: late.take())), [2, 3, 4]
            )
            return early

        async with asyncio.timeout(3):
            queue = await ep.run_async(program.scoped())
            self.assertTrue(await ep.run_async(queue.is_shutdown()))

    async def test_subscribing_during_an_effectful_write(self):
        @ep.gen
        def program():
            ref = yield from ep.SubscriptionRef.make(0)
            start, release = ep.Deferred(), ep.Deferred()
            writer = yield from ref.update_effect(
                lambda _: start.succeed(None).and_then(release.wait())
            ).fork()
            yield from start.wait()
            sub = yield from ref.subscribe().fork()
            yield from release.succeed(1)
            yield from writer.join()
            queue = yield from sub.join()
            yield from ref.set(2)
            self.assertEqual((yield from queue.take()), 1)
            self.assertEqual((yield from queue.take()), 2)

        async with asyncio.timeout(3):
            await ep.run_async(program.scoped())
