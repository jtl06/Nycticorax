import unittest
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from nycti.startup import compute_discord_start_backoff_seconds, is_retryable_discord_start_error


class MaintenanceModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_maintenance_does_not_open_database_or_start_bot(self):
        from nycti.main import run

        with patch("nycti.main.Settings.from_env", return_value=SimpleNamespace(maintenance_mode=True)), \
                patch("nycti.main.Database") as database, patch("nycti.main.build_nycti_bot") as bot:
            task = asyncio.create_task(run())
            await asyncio.sleep(0)
            database.assert_not_called()
            bot.assert_not_called()
            self.assertFalse(task.done())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


class MainStartupRetryTests(unittest.TestCase):
    def test_compute_backoff_grows_then_caps(self) -> None:
        for attempt, expected in ((1, 15), (2, 30), (3, 60), (10, 300)):
            with self.subTest(attempt=attempt):
                self.assertEqual(compute_discord_start_backoff_seconds(attempt), expected)

    def test_retryable_discord_start_error_classification(self) -> None:
        class FakeDiscordHTTPException(Exception):
            def __init__(self) -> None:
                self.status = 429

            def __str__(self) -> str:
                return "Access denied | discord.com used Cloudflare to restrict access | Error 1015"

        cases: tuple[tuple[str, Exception, bool], ...] = (
            ("cloudflare 1015 is retryable", FakeDiscordHTTPException(), True),
            ("non-http exception is not retryable", RuntimeError("boom"), False),
        )
        for name, exc, expected in cases:
            with self.subTest(case=name):
                self.assertIs(is_retryable_discord_start_error(exc), expected)


if __name__ == "__main__":
    unittest.main()
