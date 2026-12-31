import unittest
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from nycti.startup import compute_discord_start_backoff_seconds, is_retryable_discord_start_error


class MaintenanceModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_maintenance_does_not_open_database_or_start_bot(self):
        from nycti.main import run

        with patch("nycti.main.Settings.from_env", return_value=SimpleNamespace(maintenance_mode=True)), \
                patch("nycti.runtime.Database") as database, patch("nycti.main.NyctiBot") as bot:
            task = asyncio.create_task(run())
            await asyncio.sleep(0)
            database.assert_not_called()
            bot.assert_not_called()
            self.assertFalse(task.done())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_migration_disposes_engine_before_opening_providers(self):
        from nycti.runtime import open_runtime

        with patch("nycti.runtime.Database") as db, patch("nycti.runtime.build_llm_client") as provider:
            db.return_value.engine.dispose = AsyncMock()
            db.return_value.init_models = AsyncMock(side_effect=RuntimeError("migration"))
            with self.assertRaisesRegex(RuntimeError, "migration"):
                async with open_runtime(SimpleNamespace()):
                    self.fail("runtime should not open")
            provider.assert_not_called()
            db.return_value.engine.dispose.assert_awaited_once()

    async def test_discord_retry_reuses_process_resources(self):
        from nycti.main import run

        settings = SimpleNamespace(maintenance_mode=False, io_max_workers=1, discord_token="test",
                                   anthropic_chat_profile="", anthropic_memory_profile="",
                                   exa_api_key=None, tavily_api_key=None)
        first, second = MagicMock(), MagicMock()
        first.start = AsyncMock(side_effect=RuntimeError("retry"))
        second.start = AsyncMock()
        with (
            patch("nycti.main.Settings.from_env", return_value=settings),
            patch("nycti.main.configure_io_workers"),
            patch("nycti.main.resource_profile_hook"),
            patch("nycti.main.is_retryable_discord_start_error", return_value=True),
            patch("nycti.main.asyncio.sleep", new_callable=AsyncMock),
            patch("nycti.main.NyctiBot", side_effect=[first, second]),
            patch("nycti.runtime.Database") as db,
            patch("nycti.runtime.build_llm_client") as provider,
        ):
            db.return_value.init_models = AsyncMock()
            db.return_value.engine.dispose = AsyncMock()
            provider.return_value.close = AsyncMock()
            await run()
            second.start.assert_awaited_once()
            db.assert_called_once()
            db.return_value.init_models.assert_awaited_once()
            provider.assert_called_once()
            provider.return_value.close.assert_awaited_once()
            db.return_value.engine.dispose.assert_awaited_once()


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
