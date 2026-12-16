import unittest
from datetime import datetime, timedelta, timezone

from nycti.discord.logs import _resolve_window
from nycti.usage import (
    DebugTimingRow,
    ToolRow,
    UsageLogsSnapshot,
    UsageRow,
    build_usage_logs_snapshot,
    format_usage_logs_report,
)


class UsageSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_usage_aggregates_respect_window_guild_and_context(self):
        from nycti.config import Settings
        from nycti.db.models import UsageEvent
        from nycti.db.session import Database

        db = Database(Settings(discord_token="test", openai_api_key="test", database_url="sqlite+aiosqlite:///:memory:"))
        self.addAsyncCleanup(db.engine.dispose)
        await db.init_models()
        now = datetime.now(timezone.utc)
        async with db.session() as session:
            for guild, feature, days in [(1, "chat_reply", 0), (1, "memory_extract", 0),
                                         (2, "chat_reply", 0), (1, "chat_reply", 3)]:
                session.add(UsageEvent(
                    guild_id=guild, feature=feature, model="test", created_at=now - timedelta(days=days),
                    prompt_tokens=8, completion_tokens=2, total_tokens=10,
                ))
            await session.flush()
            stats = await build_usage_logs_snapshot(session, since=now - timedelta(days=1), guild_id=1)
            self.assertEqual((2, 20, 10), (stats.usage_event_count, stats.total_tokens, stats.context_total_tokens))
            self.assertEqual([UsageRow("test", 2, 16, 4, 20)], stats.model_rows)
            self.assertEqual({"chat_reply", "memory_extract"}, {row.label for row in stats.category_rows})


class LogsFormattingTests(unittest.TestCase):
    def test_format_usage_logs_report_renders_models_features_and_tools(self) -> None:
        snapshot = UsageLogsSnapshot(
            usage_event_count=42,
            prompt_tokens=80000,
            completion_tokens=43456,
            total_tokens=123456,
            context_prompt_tokens=32000,
            context_completion_tokens=4456,
            context_total_tokens=36456,
            model_rows=[
                UsageRow(
                    label="https://clarifai.com/moonshotai/chat-completion/models/Kimi-K2_5",
                    event_count=30,
                    prompt_tokens=70000,
                    completion_tokens=30000,
                    total_tokens=100000,
                )
            ],
            category_rows=[
                UsageRow(
                    label="chat_reply",
                    event_count=20,
                    prompt_tokens=60000,
                    completion_tokens=20000,
                    total_tokens=80000,
                )
            ],
            tool_rows=[
                ToolRow(
                    tool_name="youtube_transcript",
                    event_count=10,
                    ok_count=9,
                    error_count=1,
                    empty_count=0,
                    avg_latency_ms=740,
                )
            ],
            debug_timing_rows=[
                DebugTimingRow(
                    part="timing_model_ms",
                    event_count=3,
                    avg_latency_ms=2100,
                    max_latency_ms=4800,
                ),
                DebugTimingRow(
                    part="timing_total_ms",
                    event_count=3,
                    avg_latency_ms=3200,
                    max_latency_ms=6500,
                ),
                DebugTimingRow(
                    part="timing_context_ms",
                    event_count=3,
                    avg_latency_ms=300,
                    max_latency_ms=500,
                ),
                DebugTimingRow(
                    part="timing_other_ms",
                    event_count=3,
                    avg_latency_ms=800,
                    max_latency_ms=1200,
                ),
            ],
        )
        rendered = format_usage_logs_report(
            snapshot,
            window_label="last 24h",
            now=datetime(2026, 4, 17, 12, 0, tzinfo=timezone.utc),
        )

        self.assertIn("Usage logs for `last 24h`", rendered)
        self.assertIn("```text", rendered)
        self.assertIn("llm ev=42", rendered)
        self.assertIn("ctx t=36,456", rendered)
        self.assertIn("clarif kimi-k2.5", rendered)
        self.assertNotIn("https://clarifai.com/moonshotai/chat-completion/models/Kimi-K2_5", rendered)
        self.assertIn("reply", rendered)
        self.assertIn("yt_transcript", rendered)
        self.assertNotIn("1m ago", rendered)
        self.assertIn("timing_ms (avg phases add to total)", rendered)
        self.assertIn("phase   | avg  | share  | n", rendered)
        self.assertIn("total   | 3200 | 100.0%", rendered)
        self.assertIn("model   | 2100 | 65.6%", rendered)
        self.assertIn("context | 300", rendered)
        self.assertIn("other   | 800", rendered)
        self.assertIn("model            | ev | p      | c      | t", rendered)
        self.assertIn("feature | ev | p      | c      | t", rendered)
        self.assertNotIn("\nby_feature\nfeature", rendered)
        self.assertNotIn("\ntools\ntool", rendered)
        self.assertIn("yt_transcript | 10    | 9  | 1   | 0     | 740", rendered)
        self.assertNotIn("timing_model_ms", rendered)
        self.assertIn("2100", rendered)
        self.assertNotIn("...", rendered)
        self.assertNotIn("10   \n", rendered)
        self.assertLessEqual(len(rendered), 1900)
        self.assertTrue(rendered.endswith("```"))

    def test_format_usage_logs_report_handles_empty_sections(self) -> None:
        snapshot = UsageLogsSnapshot(
            usage_event_count=0,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            context_prompt_tokens=0,
            context_completion_tokens=0,
            context_total_tokens=0,
            model_rows=[],
            category_rows=[],
            tool_rows=[],
            debug_timing_rows=[],
        )
        rendered = format_usage_logs_report(snapshot, window_label="last 6h")

        self.assertIn("model", rendered)
        self.assertIn("feature", rendered)
        self.assertNotIn("model + feature", rendered)
        self.assertIn("tool", rendered)
        self.assertNotIn("by_model", rendered)
        self.assertNotIn("by_feature", rendered)
        self.assertNotIn("\ntools\n", rendered)
        self.assertIn("timing_ms", rendered)
        self.assertIn("(none)", rendered)
        self.assertTrue(rendered.endswith("```"))

    def test_resolve_window_handles_week_and_custom(self) -> None:
        now = datetime(2026, 4, 17, 12, 0, tzinfo=timezone.utc)
        week_since, week_label = _resolve_window(period="week", hours=None, now=now)
        custom_since, custom_label = _resolve_window(
            period="custom",
            hours=36,
            now=now,
        )

        self.assertEqual(week_since, now - timedelta(days=7))
        self.assertEqual(week_label, "last 7d")
        self.assertEqual(custom_since, now - timedelta(hours=36))
        self.assertEqual(custom_label, "last 36h")


if __name__ == "__main__":
    unittest.main()
