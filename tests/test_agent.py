import asyncio
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from nycti.agent import AgentRequest, ReplayContext
from nycti.bot_support import build_isolated_benchmark_context
from nycti.chat.tools.market import MarketResult
from nycti.chat.run_state import AgentRun, AgentStep, StopReason, ToolOutcome, ToolStatus
from nycti.config import Settings
from nycti.db.session import Database
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import LLMChatTurn, LLMUsage
from nycti.bot import NyctiBot
from nycti.runtime import Runtime, build_application


def _turn(text, *calls):
    usage = LLMUsage("chat_reply", "fixture", 10, 2, 12, 0.0)
    return LLMChatTurn(text, text, usage, list(calls), "", "tool_calls" if calls else "stop")


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = Settings(
            discord_token="test", openai_api_key="test", database_url="sqlite+aiosqlite:///:memory:",
            openai_chat_model="fixture", openai_vision_model="fixture-vision",
        )
        self.database = Database(self.settings)
        self.addAsyncCleanup(self.database.engine.dispose)
        self.llm = SimpleNamespace(complete_chat_turn=AsyncMock(), fallback_client=None)
        self.runtime = Runtime(self.settings, self.database, self.llm)
        self.request = AgentRequest(
            prompt="That was wrong", user_id=1, user_name="Tester", user_global_name="Tester",
            guild_id=2, channel_id=3, source_message_id=4,
        )

    async def test_discord_feedback_receipt_belongs_to_one_run(self):
        bot = NyctiBot(self.runtime)
        self.addAsyncCleanup(bot.close)
        self.assertIs(bot.agent.tools.executor.bot, bot)
        self.assertIs(bot.agent.tools.executor.memory_service, bot.services.memory)
        await self.database.init_models()
        self.llm.complete_chat_turn.side_effect = [
            _turn("", LLMToolCall("issue", "report_issue", '{"reason":"Wrong team"}')),
            _turn("I mixed up the teams."),
            _turn("Got it."),
        ]
        with (
            patch("nycti.agent.prepare_chat_context", return_value=build_isolated_benchmark_context()),
            patch("nycti.feedback.record_response_feedback", return_value=SimpleNamespace(found=True, logged=True)) as log,
        ):
            first = await bot.agent.respond(self.request)
            second = await bot.agent.respond(self.request)
        log.assert_awaited_once()
        self.assertTrue(first.correction_context)
        self.assertFalse(second.correction_context)
        self.assertEqual(first.text, "I mixed up the teams.")
        self.assertEqual(first.stop_reason, StopReason.FINAL_TEXT)
        self.assertEqual(first.steps[-1].state, AgentStep.DONE)
        self.assertEqual([len(first.usage), len(second.usage)], [2, 1])
        self.assertEqual(self.llm.complete_chat_turn.await_count, 3)

    async def test_replay_bypasses_live_foreground_route(self):
        await self.database.init_models()
        live = SimpleNamespace(complete_chat_turn=AsyncMock(return_value=_turn("Live.")))
        factory = Mock(return_value=live)
        agent, _ = build_application(replace(self.runtime, foreground_factory=factory))
        self.addAsyncCleanup(agent.close)
        self.llm.complete_chat_turn.return_value = _turn("Replay.")
        context = build_isolated_benchmark_context()
        with patch("nycti.agent.prepare_chat_context", return_value=context):
            reply = await agent.respond(self.request)
        replay = await agent.respond(replace(self.request, replay=ReplayContext(prepared=context)))
        self.assertEqual((reply.text, replay.text), ("Live.", "Replay."))
        factory.assert_called_once_with()
        live.complete_chat_turn.assert_awaited_once()
        self.llm.complete_chat_turn.assert_awaited_once()

    async def test_context_failure_drains_parallel_vision(self):
        agent, _ = build_application(self.runtime)
        self.addAsyncCleanup(agent.close)
        started, stopped = asyncio.Event(), asyncio.Event()

        async def vision(**kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        async def fail_context(*args, **kwargs):
            await asyncio.wait_for(started.wait(), timeout=1)
            raise RuntimeError("context failed")

        agent.vision = SimpleNamespace(build_context=vision)
        self.request.image_attachment_urls.append("https://example.invalid/fixture.png")
        with (
            patch("nycti.agent.should_include_images_in_chat_request", return_value=False),
            patch("nycti.agent.prepare_chat_context", fail_context),
            self.assertRaisesRegex(RuntimeError, "context failed"),
        ):
            await agent.respond(self.request)
        self.assertTrue(stopped.is_set())
        self.llm.complete_chat_turn.assert_not_awaited()

    async def test_quote_coverage_counts_instruments_not_sessions_or_other_batches(self):
        agent, _ = build_application(self.runtime)
        self.addAsyncCleanup(agent.close)
        runner = agent.tools
        quotes = AsyncMock(side_effect=[
            [MarketResult("day and night", timestamp_count=2), MarketResult("unknown"), MarketResult("unknown")],
            [MarketResult("day", timestamp_count=1), MarketResult("night", timestamp_count=1)],
        ])
        self.enterContext(patch("nycti.chat.tools.market.quote_results", quotes))
        run = AgentRun(messages=[])
        for call_id, symbols in (("a", '["AAA","BBB","CCC"]'), ("b", '["DDD","EEE"]')):
            call = LLMToolCall(call_id, "quote", '{"symbols":' + symbols + '}')
            outcome, = await runner.run(
                [call], user_id=1, guild_id=None, channel_id=None, source_message_id=None,
                run_id=run.run_id, step_index=1, permissions=run.permissions,
            )
            run.record_outcome(outcome)
        quotes = run.evidence.quotes
        self.assertEqual((3, 1), (quotes.largest_batch, quotes.timestamped))
        self.assertEqual(("AAA", "BBB", "CCC", "DDD", "EEE"), quotes.complete)

    def test_source_projection_is_bounded_and_updates_after_each_batch(self):
        run = AgentRun(messages=[])
        run.record_outcome(ToolOutcome(
            "1", "memory_search", "{}", ToolStatus.OK, "private", provenance=("https://private.invalid/",),
        ))
        first = run.evidence
        self.assertIs(first, run.evidence)
        self.assertFalse(first.public_sources)
        urls = tuple(f"https://example.org/{i}" for i in range(7))
        run.record_outcome(ToolOutcome("2", "web", "{}", ToolStatus.OK, "results", provenance=urls))
        self.assertIsNot(first, run.evidence)
        self.assertEqual(len(run.evidence.public_sources), 5)
        self.assertTrue(set(run.evidence.public_sources).issubset(urls))
