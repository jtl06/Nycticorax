import asyncio
from time import perf_counter
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from tool_fakes import tool_outcome
from nycti.chat.tool_io import RequestScope
from nycti.agent import AgentRequest
from nycti.context_assembly import AssembledContext
from nycti.replay import ReplayRequest
from nycti_benchmarks.discord_context import build_isolated_benchmark_context
from nycti.market_models import MarketResult
from nycti.chat.contracts import AgentReply, AgentStep, StopReason
from nycti.chat.run_state import AgentRun
from nycti.chat.tool_io import ToolStatus
from nycti.config import Settings
from nycti.db.session import Database
from nycti.llm.responses_adapter import build_responses_request
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import LLMChatTurn, LLMResult, LLMUsage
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

    async def test_procedure_learning_requires_explicit_opt_in(self):
        for enabled in (False, True):
            settings = replace(self.settings, procedural_memory_enabled=enabled)
            bot = NyctiBot(replace(self.runtime, settings=settings))
            self.addAsyncCleanup(bot.close)
            self.assertEqual(enabled, bot.services.procedures is not None)
            self.assertEqual(enabled, bot._background_procedure_learner is not None)
            self.assertIsNotNone(bot.services.memory)

    async def test_learning_uses_the_live_request_only_after_successful_delivery(self):
        agent, _ = build_application(self.runtime)
        self.addAsyncCleanup(agent.close)
        recent = [f"line {n}" for n in range(agent.settings.channel_context_limit)]
        for status, complete, live, learn in (
            ("success", True, True, True), ("recovered", True, True, True),
            ("failed", True, True, False), ("fallback", True, True, False),
            ("success", False, True, False), ("success", True, False, False),
        ):
            with self.subTest(status=status, complete=complete, live=live):
                request = replace(self.request, include_memories=live, context_lines=["old", *recent])
                reply = AgentReply("answer", {}, StopReason.FINAL_TEXT, status, correction_context=True)
                memory, procedures = Mock(), Mock()
                procedures.schedule_from_reply.return_value = False
                agent.after_delivery(request, reply, complete=complete, memory=memory, procedures=procedures)
                if learn:
                    memory.schedule.assert_called_once_with(
                        guild_id=2, channel_id=3, user_id=1, source_message_id=4,
                        current_message=request.prompt, recent_context="\n".join(recent), correction_context=True,
                    )
                    procedures.schedule_from_reply.assert_called_once_with(
                        guild_id=2, channel_id=3, user_id=1, source_message_id=4, request_text=request.prompt, reply=reply,
                    )
                    self.assertEqual(reply.metrics, {"procedure_learning_queued": 0})
                else:
                    memory.schedule.assert_not_called()
                    procedures.schedule_from_reply.assert_not_called()
                    self.assertEqual(reply.metrics, {})

    async def test_watch_proposal_does_not_become_a_personal_preference_or_procedure(self):
        agent, _ = build_application(self.runtime)
        self.addAsyncCleanup(agent.close)
        memory, procedures = Mock(), Mock()
        reply = AgentReply("Confirm", {}, StopReason.FINAL_TEXT, "success", successful_tools=frozenset({"market_watch"}))
        agent.after_delivery(self.request, reply, complete=True, memory=memory, procedures=procedures)
        memory.schedule.assert_not_called()
        procedures.schedule_from_reply.assert_not_called()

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
            patch("nycti.feedback.ResponseDiagnostics.report", return_value=SimpleNamespace(found=True, logged=True)) as log,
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
        replay = await agent.respond(ReplayRequest(prompt=self.request.prompt, prepared=context))
        self.assertEqual((reply.text, replay.text), ("Live.", "Replay."))
        factory.assert_called_once_with()
        live.complete_chat_turn.assert_awaited_once()
        self.llm.complete_chat_turn.assert_awaited_once()
        schemas = self.llm.complete_chat_turn.await_args.kwargs["tools"]
        self.assertNotIn("memory_search", {item["function"]["name"] for item in schemas})

    async def test_dynamic_hints_do_not_change_provider_prefix_or_leak_into_replays(self):
        await self.database.init_models()
        agent, _ = build_application(self.runtime)
        self.addAsyncCleanup(agent.close)
        context = build_isolated_benchmark_context()
        agent.emoji_prompt = Mock(side_effect=["first-guild-hint", "second-guild-hint"])
        self.llm.complete_chat_turn.return_value = _turn("Done.")
        with patch("nycti.agent.prepare_chat_context", return_value=context):
            for prompt in ("hello", "read https://example.org/news"):
                await agent.respond(replace(self.request, prompt=prompt))
        await agent.respond(ReplayRequest(prompt=self.request.prompt, prepared=context))
        self.assertEqual(agent.emoji_prompt.call_count, 2)
        payloads = [
            build_responses_request(
                model="fixture", messages=call.kwargs["messages"], tools=call.kwargs["tools"],
                temperature=0, max_tokens=700, reasoning_effort="high",
            )
            for call in self.llm.complete_chat_turn.await_args_list
        ]
        first, second, replay = payloads
        self.assertEqual(first["prompt_cache_key"], second["prompt_cache_key"])
        self.assertNotIn("guild-hint", str(first["input"][0]))
        self.assertIn("first-guild-hint", str(first["input"][1]))
        self.assertIn("second-guild-hint", str(second["input"][1]))
        self.assertIn("Likely relevant (nonbinding hint): url_extract", str(second["input"]))
        self.assertNotIn("guild-hint", str(replay["input"]))

    async def test_cancel_after_watchlist_commit_keeps_receipt_in_discord(self):
        from nycti.db.models import UserSettings
        from nycti.discord.message_pipeline import DiscordTurn
        from nycti.request_control import ActiveRequestRegistry

        await self.database.init_models()
        async with self.database.session() as session:
            session.add(UserSettings(user_id=1, memory_enabled=True))
            await session.commit()
        agent, _ = build_application(self.runtime)
        self.addAsyncCleanup(agent.close)
        started = asyncio.Event()

        async def complete(**kwargs):
            if not any(item["role"] == "tool" for item in kwargs["messages"]):
                return _turn("", LLMToolCall("edit", "watchlist", '{"action":"replace","symbols":["AMD"],"finish":false}'))
            started.set()
            await asyncio.Future()

        self.llm.complete_chat_turn.side_effect = complete
        registry = ActiveRequestRegistry()
        bot = SimpleNamespace(
            agent=agent, user=SimpleNamespace(id=8), _active_requests=registry,
            _message_context_collector=SimpleNamespace(collect=AsyncMock(return_value=AssembledContext())),
            _remember_member_objects=AsyncMock(), _depth_preferences={}, _memory_debug_enabled_users=set(),
            _thinking_enabled_users=set(),
        )
        message = SimpleNamespace(
            id=4, author=SimpleNamespace(id=1, display_name="Tester", global_name="Tester"),
            guild=SimpleNamespace(id=2), channel=SimpleNamespace(id=3), mentions=[], reply=AsyncMock(),
        )
        with (patch("nycti.agent.prepare_chat_context", return_value=build_isolated_benchmark_context()),
              patch("nycti.discord.message_pipeline._try_send_typing_once", new=AsyncMock()),
              patch("nycti.discord.message_pipeline._send_typing_while_pending", new=AsyncMock())):
            task = asyncio.create_task(DiscordTurn(bot, message, "save AMD and check news", perf_counter()).run())
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertTrue(registry.cancel((3, 1)))
                await asyncio.wait_for(task, 1)
            finally:
                await registry.close()
        self.assertIn("Saved your watchlist: AMD.", message.reply.await_args.args[0])
        # A single in-memory SQLite connection cannot run the writer and this check concurrently.
        await agent.close()
        async with self.database.session() as session:
            self.assertEqual((await session.get(UserSettings, 1)).market_watchlist, ["AMD"])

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

    async def test_only_separate_vision_uses_a_prepass_and_records_its_usage(self):
        from sqlalchemy import select
        from nycti.db.models import UsageEvent

        await self.database.init_models()
        usage = LLMUsage("vision_context", "fixture-vision", 7, 2, 9, 0.0)
        self.llm.complete_chat = AsyncMock(return_value=LLMResult("blue chart", usage))
        self.llm.complete_chat_turn.return_value = _turn("Done.")
        url = "https://example.invalid/chart.png"
        request = replace(self.request, image_attachment_urls=[url], image_context_lines=["current chart"])
        for model in ("fixture", "fixture-vision"):
            settings = replace(self.settings, openai_vision_model=model)
            agent, _ = build_application(replace(self.runtime, settings=settings))
            with patch("nycti.agent.prepare_chat_context", return_value=build_isolated_benchmark_context()):
                await agent.respond(request)
            await agent.close()
            content = self.llm.complete_chat_turn.await_args.kwargs["messages"][1]["content"]
            self.assertIn("current chart", str(content))
            if model == "fixture":
                self.llm.complete_chat.assert_not_awaited()
                self.assertEqual(content[1]["image_url"]["url"], url)
            else:
                self.llm.complete_chat.assert_awaited_once()
                self.assertIn("blue chart", content)
                self.assertNotIn(url, content)
        async with self.database.session() as session:
            event = (await session.scalars(select(UsageEvent).where(UsageEvent.feature == "vision_context"))).one()
            self.assertEqual((event.guild_id, event.channel_id, event.user_id, event.total_tokens), (2, 3, 1, 9))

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
                [call], scope=RequestScope(user_id=1),
            )
            run.record_outcome(outcome)
        quotes = run.evidence.quotes
        self.assertEqual((3, 1), (quotes.largest_batch, quotes.timestamped))
        self.assertEqual(("AAA", "BBB", "CCC", "DDD", "EEE"), quotes.complete)

    def test_source_projection_is_bounded_and_updates_after_each_batch(self):
        run = AgentRun(messages=[])
        run.record_outcome(tool_outcome(
            "1", "memory_search", "{}", ToolStatus.OK, "private", provenance=("https://private.invalid/",),
        ))
        first = run.evidence
        self.assertIs(first, run.evidence)
        self.assertFalse(first.public_sources)
        urls = tuple(f"https://example.org/{i}" for i in range(7))
        run.record_outcome(tool_outcome("2", "web", "{}", ToolStatus.OK, "results", provenance=urls))
        self.assertIsNot(first, run.evidence)
        self.assertEqual(len(run.evidence.public_sources), 5)
        self.assertTrue(set(run.evidence.public_sources).issubset(urls))
