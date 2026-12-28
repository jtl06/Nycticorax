import asyncio
import unittest

from nycti.request_control import ActiveRequestRegistry, RequestBusy, RequestCancelled, RequestUpdates


class ActiveRequestRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_same_request_updates_ignore_replays_and_unrelated_threads(self):
        registry = ActiveRequestRegistry()
        inbox = RequestUpdates(10, progress_id=11)
        key = (1, 2)

        async def work():
            self.assertFalse(registry.steer((1, 3), 12, "other caller"))
            self.assertFalse(registry.steer((3, 2), 12, "other channel"))
            self.assertFalse(registry.steer(key, 12, "other reply", reply_to=9))
            self.assertFalse(registry.steer(key, 12, "a" * 2001))
            self.assertTrue(registry.steer(key, 12, "one", reply_to=11))
            self.assertTrue(registry.steer(key, 12, "one"))
            self.assertTrue(registry.steer(key, 13, "two"))
            self.assertEqual(["one", "two"], inbox.take())
            self.assertTrue(registry.steer(key, 14, "three"))
            self.assertFalse(registry.steer(key, 15, "four"))
            self.assertEqual(["three"], inbox.take())

        await registry.run(key, work(), updates=inbox)
        self.assertFalse(registry.steer(key, 16, "late"))

    async def test_release_after_success_and_error(self):
        registry = ActiveRequestRegistry()
        key = (101, 202)

        async def fail():
            self.assertTrue(registry.has_active(key))
            raise ValueError("failed")

        with self.assertRaises(ValueError):
            await registry.run(key, fail())
        self.assertEqual(await registry.run(key, asyncio.sleep(0, result="ok")), "ok")
        self.assertFalse(registry.has_active(key))

    async def test_duplicate_rejection_and_user_cancellation(self):
        registry = ActiveRequestRegistry()
        key = (111, 222)
        task = asyncio.create_task(registry.run(key, asyncio.sleep(30)))
        await asyncio.sleep(0)
        with self.assertRaises(RequestBusy):
            await registry.run(key, asyncio.sleep(0))
        self.assertTrue(registry.cancel(key))
        self.assertFalse(registry.cancel(key))
        with self.assertRaises(RequestCancelled):
            await task
        self.assertFalse(registry.has_active(key))

    async def test_cancel_all_and_shutdown_have_different_semantics(self):
        for shutdown in (False, True):
            registry = ActiveRequestRegistry()
            tasks = [asyncio.create_task(registry.run((1, user), asyncio.sleep(30))) for user in (1, 2)]
            await asyncio.sleep(0)
            if shutdown:
                await registry.close()
                with self.assertRaises(asyncio.CancelledError):
                    await registry.run((1, 3), asyncio.sleep(0))
            else:
                self.assertEqual(registry.cancel_all(), 2)
            for task in tasks:
                with self.assertRaises(asyncio.CancelledError if shutdown else RequestCancelled):
                    await task
            self.assertEqual(len(registry), 0)

    async def test_parent_cancellation_is_not_a_user_cancel(self):
        registry = ActiveRequestRegistry()
        task = asyncio.create_task(registry.run((1, 2), asyncio.sleep(30)))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(len(registry), 0)
