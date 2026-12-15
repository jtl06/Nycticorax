from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, Mock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from nycti.db.models import AgentRunEvent, AgentStepEvent, AppState, Base, MessageDebugEvent, ToolCallEvent, UsageEvent
from nycti.timing import build_additive_timing_metrics
from nycti.usage import (
    prune_action_idempotency_before, prune_agent_telemetry_before, prune_message_debug_events_before,
    prune_usage_events_before, record_message_debug_stats,
)


class UsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_profile_timings_are_persisted_with_additive_totals(self) -> None:
        session = Mock(flush=AsyncMock())
        await record_message_debug_stats(
            session, guild_id=1, channel_id=2, user_id=3, source_message_id=4,
            metrics={"end_to_end_ms": 1000, "context_fetch_ms": 100, "ctx_recent_ms": 60,
                     "ctx_reply_ms": 20, "ctx_prompt_ms": 2, "ctx_unrelated": 10},
        )
        parts = {event.part: event.latency_ms for event in session.add_all.call_args.args[0]}
        self.assertEqual(parts["timing_total_ms"], 1000)
        self.assertEqual({k: v for k, v in parts.items() if k.startswith("ctx_")},
                         {"ctx_recent_ms": 60, "ctx_reply_ms": 20, "ctx_prompt_ms": 2})
        session.flush.assert_awaited_once()

    def test_additive_timing_metrics_partition_end_to_end_wall_time(self) -> None:
        phases = build_additive_timing_metrics(
            {
                "end_to_end_ms": 10_000,
                "context_fetch_ms": 400,
                "reply_generation_ms": 9_200,
                "routing_latency_ms": 9_500,
                "chat_llm_ms": 5_000,
                "tool_execution_wall_ms": 2_000,
                "web_search_ms": 1_700,
                "stock_quote_ms": 1_200,
                "memory_retrieval_ms": 500,
                "vision_wait_ms": 100,
                "chat_commit_ms": 20,
                "reply_send_ms": 300,
            }
        )

        self.assertEqual(10_000, phases["timing_total_ms"])
        self.assertEqual(2_000, phases["timing_tools_ms"])
        self.assertNotIn("routing_latency_ms", phases)
        self.assertNotIn("web_search_ms", phases)
        self.assertEqual(
            phases["timing_total_ms"],
            sum(
                value
                for key, value in phases.items()
                if key != "timing_total_ms"
            ),
        )

    async def test_retention_removes_only_expired_telemetry_and_send_claims(self) -> None:
        cutoff = datetime(2026, 1, 1, tzinfo=timezone.utc)
        old = cutoff - timedelta(seconds=1)
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session:
            session.add(AppState(key="unrelated", value="keep", updated_at=old))
            for label, stamp in (("old", old), ("boundary", cutoff)):
                session.add_all([
                    UsageEvent(feature=label, model="model", created_at=stamp),
                    MessageDebugEvent(part=label, created_at=stamp),
                    AgentRunEvent(run_id=label, final_status="ok", created_at=stamp),
                    AgentStepEvent(run_id=label, step_index=1, state="model", prompt_version="1", created_at=stamp),
                    ToolCallEvent(tool_name=label, created_at=stamp),
                    AppState(key=f"send_once:{label}", value="1", updated_at=stamp),
                ])
            await session.commit()
            for prune, count in ((prune_usage_events_before, 1), (prune_message_debug_events_before, 1),
                                 (prune_agent_telemetry_before, 3), (prune_action_idempotency_before, 1)):
                with self.subTest(prune=prune.__name__):
                    self.assertEqual(await prune(session, cutoff=cutoff), count)
            await session.commit()
            for column in (UsageEvent.feature, MessageDebugEvent.part, AgentRunEvent.run_id,
                           AgentStepEvent.run_id, ToolCallEvent.tool_name):
                with self.subTest(column=str(column)):
                    self.assertEqual((await session.scalars(select(column))).all(), ["boundary"])
            self.assertCountEqual((await session.scalars(select(AppState.key))).all(),
                                  ["send_once:boundary", "unrelated"])
