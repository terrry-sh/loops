import asyncio
from unittest import IsolatedAsyncioTestCase

import eppect as ep


class StreamChangesTest(IsolatedAsyncioTestCase):
    async def test_changes_cross_chunks_and_allow_none_and_repeats(self):
        for size in (1, 2, 5, 4096):
            values = [None, None, [], [], [], None, [1], [1]]
            stream = ep.Stream.from_iterable(values, chunk_size=size).changes()
            self.assertEqual(ep.run_sync(stream.run_collect()), [None, [], None, [1]])
        self.assertEqual(
            ep.run_sync(ep.Stream.from_iterable([]).changes().run_collect()), []
        )

    async def test_comparison_uses_current_then_last_emitted(self):
        stream = ep.Stream.from_iterable([5, 6, 7, 2], chunk_size=2)
        result = stream.changes_with(lambda current, last: 0 <= current - last < 2)
        self.assertEqual(await ep.run_async(result.run_collect()), [5, 7, 2])

    async def test_accumulator_is_lazy_and_private_to_each_run(self):
        opened = []

        def start():
            opened.append(True)
            return []

        def step(state, item):
            state.append(item)
            return state, state if item % 2 == 0 else ()

        async def source():
            for value in range(1, 5):
                await asyncio.sleep(0)
                yield value

        stream = ep.Stream.from_async_iterable(source).map_accum(start, step)
        await ep.run_async(stream.take(0).run_drain())
        self.assertFalse(opened)
        run = stream.run_collect()
        results = await asyncio.gather(ep.run_async(run), ep.run_async(run))
        self.assertEqual(results, [[1, 2, 1, 2, 3, 4]] * 2)
        self.assertEqual(len(opened), 2)

    async def test_skips_empty_chunks_and_closes_early(self):
        closed = []

        def source():
            try:
                yield from [1] * 5000
                yield 2
                self.fail("pulled after take")
            finally:
                closed.append(True)

        stream = ep.Stream.from_iterator(source, chunk_size=1).changes()
        self.assertEqual(await ep.run_async(stream.take(2).run_collect()), [1, 2])
        self.assertTrue(closed)

    async def test_preserves_typed_failure(self):
        stream = ep.Stream.from_iterable([0, 0]).concat(
            ep.Stream.from_effect(ep.fail("end"))
        )
        self.assertEqual(
            await ep.run_async(stream.changes().run_collect().result()), ep.Err("end")
        )
