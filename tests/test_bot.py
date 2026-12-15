import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from nycti.discord.reply_delivery import send_message_reply_chunks

from nycti.request_control import ActiveRequestRegistry
from nycti.agent import Agent, AgentRequest, ReplayContext
from nycti.bot_support import BENCHMARK_USER_ID, build_isolated_benchmark_context
from nycti.chat.run_state import AgentReply, AnswerProfile, EvidenceMode, StopReason
from nycti.discord.core import (
    format_runtime_preference_status,
    register_core_commands,
    set_user_depth_preference,
)
from nycti.discord.invocation import InvocationReason
from nycti.discord.help import format_help_message
from nycti.formatting import (
    IMAGE_ANALYSIS_UNAVAILABLE,
    NO_IMAGE_ANALYSIS,
    append_debug_block,
    build_multimodal_user_content,
    extract_image_attachment_urls,
    parse_discord_message_links,
    extract_think_content,
    format_channel_alias_list,
    format_current_date_context,
    format_discord_message_link,
    format_current_datetime_context,
    format_latency_debug_block,
    format_memory_debug_block,
    format_ping_message,
    format_reminder_list,
    format_thinking_block,
    normalize_discord_math,
    normalize_discord_tables,
    parse_json_object_payload,
    render_custom_emoji_aliases,
    should_include_images_in_chat_request,
    split_message_chunks,
    strip_think_blocks,
)


def _test_agent():
    async def answer(**kwargs):
        return AgentReply("benchmark answer", kwargs["metrics"], StopReason.FINAL_TEXT, "success"), []

    return Agent(
        settings=SimpleNamespace(openai_chat_model="test-chat", openai_memory_model="test-memory",
                                 openai_vision_model=None, channel_context_limit=10, discord_admin_user_id=None),
        database=SimpleNamespace(session=Mock()),
        context_builder=SimpleNamespace(memory_service=None, resolve_members=AsyncMock(), prepare=AsyncMock()),
        vision=SimpleNamespace(), orchestrator=SimpleNamespace(run_chat_with_tools=AsyncMock(side_effect=answer)),
        emoji_prompt=Mock(return_value=""),
    )


class _RateLimit(Exception):
    status = 429


def _breaker(*, tripped: bool = False):
    from nycti.discord.rate_limits import DiscordRateLimitCircuitBreaker

    breaker = DiscordRateLimitCircuitBreaker(default_cooldown_seconds=60)
    if tripped:
        breaker.record_exception(_RateLimit())
    return breaker


class _FakeTree:
    def __init__(self) -> None:
        self.commands: dict[str, object] = {}

    def command(self, *, name: str, **_kwargs):  # type: ignore[no-untyped-def]
        def decorator(callback):  # type: ignore[no-untyped-def]
            self.commands[name] = callback
            return callback

        return decorator

    def add_command(self, _command, **_kwargs) -> None:  # type: ignore[no-untyped-def]
        return None


def _core_bot(**overrides):  # type: ignore[no-untyped-def]
    tree = _FakeTree()
    fields = dict(
        tree=tree, latency=0.1, _depth_preferences={}, _latency_debug_enabled_users=set(),
        _memory_debug_enabled_users=set(), _thinking_enabled_users=set(),
    )
    fields.update(overrides)
    bot = SimpleNamespace(**fields)
    register_core_commands(bot)
    return bot, tree


def _pipeline_bot(reason=None, **extra):  # type: ignore[no-untyped-def]
    return SimpleNamespace(
        settings=SimpleNamespace(discord_guild_id=123, discord_invocation_name="nycti", channel_context_limit=10),
        user=SimpleNamespace(id=9),
        _remember_observed_members=AsyncMock(),
        _invocation_policy=SimpleNamespace(reason_for=AsyncMock(return_value=reason)),
        **extra,
    )


def _pipeline_message(**overrides):  # type: ignore[no-untyped-def]
    fields = dict(
        id=44, content="hello", author=SimpleNamespace(bot=False, id=7),
        guild=SimpleNamespace(id=123), channel=SimpleNamespace(id=55),
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _pipeline_patches(breaker, *extra):  # type: ignore[no-untyped-def]
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch("nycti.discord.message_pipeline.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker))
    stack.enter_context(patch("nycti.discord.message_pipeline.clean_trigger_content", return_value="hello"))
    for item in extra:
        stack.enter_context(item)
    return stack


def _plsfix_message():  # type: ignore[no-untyped-def]
    return SimpleNamespace(
        author=SimpleNamespace(id=42), guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2), id=3,
        jump_url="https://discord.com/channels/1/2/3", reply=AsyncMock(),
    )


def _plsfix_bot(admin_id):  # type: ignore[no-untyped-def]
    return SimpleNamespace(
        settings=SimpleNamespace(discord_admin_user_id=admin_id, error_debug_channel_id=9),
        database=SimpleNamespace(),
    )


def _feedback_bot(*, with_snapshot: bool):  # type: ignore[no-untyped-def]
    from nycti.bot import NyctiBot
    from nycti.feedback import ResponseDiagnosticCache, ResponseDiagnosticSnapshot

    bot = object.__new__(NyctiBot)
    bot._response_diagnostic_cache = ResponseDiagnosticCache()
    bot.database = SimpleNamespace()
    bot.settings = SimpleNamespace(error_debug_channel_id=99)
    if with_snapshot:
        bot._response_diagnostic_cache.record(
            ResponseDiagnosticSnapshot(
                captured_at=datetime.now(timezone.utc), guild_id=1, channel_id=2, source_message_id=3,
                source_message_url="https://discord.com/channels/1/2/3", source_user_id=4, prompt="request",
                context_lines=(), image_context_lines=(), reply_text="reply", metrics={"agent_run_id": "run"},
            ),
            bot_message_ids=[10],
        )
    return bot


class BotUtilitiesTests(unittest.TestCase):
    def test_isolated_benchmark_reply_uses_no_discord_context_or_memory_side_effects(self) -> None:
        agent = _test_agent()
        agent.database.session.side_effect = AssertionError("benchmark opened a database session")
        context = build_isolated_benchmark_context(
            now=datetime(2026, 7, 10, 15, 30, tzinfo=timezone.utc),
            personal_profile_block="- Prefers concise replies.",
            memories_block="- [private; preference] Uses Helix.",
        )
        request = AgentRequest(
            guild_id=111, channel_id=222, user_id=333, user_name="Real User", user_global_name="Real Global Name",
            prompt="Latest LumenOS release?", context_lines=["private Discord history"],
            image_context_lines=["private image context"], source_message_id=444, mentioned_user_ids=[555],
            replay=ReplayContext(context, ("[reply depth 1] [2026-07-10 15:29 UTC] MemberA: synthetic reply",)),
        )
        reply = asyncio.run(agent.respond(request))
        self.assertEqual("benchmark answer", reply.text)
        self.assertEqual("yes", reply.metrics["benchmark_isolated"])
        agent.database.session.assert_not_called()
        agent.context_builder.prepare.assert_not_awaited()
        agent.emoji_prompt.assert_not_called()
        call = agent.orchestrator.run_chat_with_tools.await_args.kwargs
        self.assertIsNone(call["guild_id"])
        self.assertIsNone(call["channel_id"])
        self.assertEqual(BENCHMARK_USER_ID, call["user_id"])
        self.assertIsNone(call["source_message_id"])
        self.assertEqual(EvidenceMode.CITED, call["evidence_mode"])
        rendered_prompt = call["messages"][1]["content"]
        self.assertIsInstance(rendered_prompt, str)
        for expected in (f"Current user: benchmark (id={BENCHMARK_USER_ID})", "Latest LumenOS release?",
                         "July 10, 2026", "Prefers concise replies", "Uses Helix", "MemberA: synthetic reply"):
            self.assertIn(expected, rendered_prompt)
        for private in ("Real User", "Real Global Name", "private Discord history", "private image context"):
            self.assertNotIn(private, rendered_prompt)

    def test_reply_generation_does_not_schedule_memory_before_delivery(self) -> None:
        session = SimpleNamespace(commit=AsyncMock())

        @asynccontextmanager
        async def transaction():
            yield session

        agent = _test_agent()
        agent.database.session.return_value = transaction()
        agent.context_builder.prepare.return_value = build_isolated_benchmark_context()
        asyncio.run(agent.respond(AgentRequest(
            guild_id=111, channel_id=222, user_id=333, user_name="Real User", user_global_name="Real User",
            prompt="fixture request", include_memories=False,
        )))
        agent.database.session.assert_called_once_with()
        agent.context_builder.resolve_members.assert_awaited_once()
        agent.context_builder.prepare.assert_awaited_once()
        session.commit.assert_awaited_once_with()
        agent.emoji_prompt.assert_called_once()
        call = agent.orchestrator.run_chat_with_tools.await_args.kwargs
        self.assertEqual(EvidenceMode.INTERNAL, call["evidence_mode"])

    def test_procedure_learning_queues_only_uncorrected_successful_tool_runs(self) -> None:
        from nycti.procedures import BackgroundProcedureLearner

        cases = (
            ("successful", {
                "agent_final_status": "success", "agent_stop_reason": "final_text", "agent_correction_count": 0,
                "agent_run_id": "run-1", "agent_successful_tool_sequence": "quote, web, quote",
                "procedure_memory_ids": "7",
            }, True),
            ("corrected", {
                "agent_final_status": "success", "agent_stop_reason": "final_text", "agent_correction_count": 1,
                "agent_successful_tool_sequence": "quote, web",
            }, False),
        )
        for name, metrics, expected in cases:
            with self.subTest(name):
                learner = object.__new__(BackgroundProcedureLearner)
                learner.schedule = Mock(return_value=True)
                scheduled = learner.schedule_from_metrics(
                    guild_id=1, channel_id=2, user_id=3, source_message_id=4,
                    request_text="Why is the market down?", metrics=metrics,
                )
                self.assertEqual(expected, scheduled)
                if expected:
                    learner.schedule.assert_called_once_with(
                        guild_id=1, channel_id=2, user_id=3, source_message_id=4, source_run_id="run-1",
                        request_text="Why is the market down?", successful_tools=("quote", "web"),
                        selected_procedure_ids=(7,), execution_recipe=(),
                    )
                else:
                    learner.schedule.assert_not_called()

    def test_context_mentions_exclude_nycti_other_bots_and_duplicates(self) -> None:
        from nycti.bot_support import select_human_mentioned_user_ids

        mentions = [
            SimpleNamespace(id=99, bot=True),
            SimpleNamespace(id=10, bot=False),
            SimpleNamespace(id=11, bot=True),
            SimpleNamespace(id=10, bot=False),
        ]
        self.assertEqual([10], select_human_mentioned_user_ids(mentions, bot_user_id=99))

    def test_depth_preference_is_per_user_and_auto_clears_it(self) -> None:
        bot = SimpleNamespace(
            _depth_preferences={}, _latency_debug_enabled_users=set(),
            _memory_debug_enabled_users=set(), _thinking_enabled_users=set(),
        )

        selected = set_user_depth_preference(bot, user_id=10, mode="deep")

        self.assertEqual(AnswerProfile.DEEP, selected)
        self.assertEqual({10: AnswerProfile.DEEP}, bot._depth_preferences)
        self.assertIn("answer depth: `deep`", format_runtime_preference_status(bot, user_id=10))
        self.assertIn("answer depth: `auto`", format_runtime_preference_status(bot, user_id=11))

        self.assertIsNone(set_user_depth_preference(bot, user_id=10, mode="auto"))
        self.assertEqual({}, bot._depth_preferences)

    def test_depth_command_sets_status_and_reset_clears_preference(self) -> None:
        bot, tree = _core_bot(
            _active_requests=SimpleNamespace(cancel=Mock(return_value=True), cancel_all=lambda: 0),
        )
        response = SimpleNamespace(send_message=AsyncMock())
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=42), guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2), response=response,
        )

        asyncio.run(tree.commands["depth"](interaction, "grounded"))  # type: ignore[operator]

        self.assertEqual(AnswerProfile.GROUNDED, bot._depth_preferences[42])
        self.assertIn("`grounded`", response.send_message.await_args.args[0])

        response.send_message.reset_mock()
        asyncio.run(tree.commands["depth"](interaction, None))  # type: ignore[operator]
        self.assertIn("answer depth: `grounded`", response.send_message.await_args.args[0])

        response.send_message.reset_mock()
        asyncio.run(tree.commands["cancel"](interaction))  # type: ignore[operator]
        bot._active_requests.cancel.assert_called_once_with((2, 42))
        self.assertIn("Cancelling", response.send_message.await_args.args[0])

        response.send_message.reset_mock()
        asyncio.run(tree.commands["reset"](interaction))  # type: ignore[operator]
        self.assertIn("Manage Server", response.send_message.await_args.args[0])
        self.assertTrue(response.send_message.await_args.kwargs["ephemeral"])
        self.assertEqual(AnswerProfile.GROUNDED, bot._depth_preferences[42])

        response.send_message.reset_mock()
        with patch("nycti.discord.common.can_manage_guild", return_value=True):
            asyncio.run(tree.commands["reset"](interaction))  # type: ignore[operator]
        self.assertEqual({}, bot._depth_preferences)
        self.assertIn("cleared per-user preferences", response.send_message.await_args.args[0])
        self.assertTrue(getattr(tree.commands["reset"], "__discord_app_commands_guild_only__", False))

    def test_reset_rejects_dm_without_clearing_runtime_state(self) -> None:
        bot, tree = _core_bot(
            _depth_preferences={42: AnswerProfile.DEEP}, _latency_debug_enabled_users={42},
            _active_requests=SimpleNamespace(cancel_all=Mock(return_value=1)),
        )
        response = SimpleNamespace(send_message=AsyncMock())
        interaction = SimpleNamespace(user=SimpleNamespace(id=42), guild=None, response=response)

        asyncio.run(tree.commands["reset"](interaction))  # type: ignore[operator]

        self.assertEqual({42: AnswerProfile.DEEP}, bot._depth_preferences)
        bot._active_requests.cancel_all.assert_not_called()
        self.assertEqual("This command only works in a server channel.", response.send_message.await_args.args[0])

    def test_unknown_user_type_cannot_manage_guild(self) -> None:
        from nycti.discord.common import can_manage_guild

        self.assertFalse(can_manage_guild(None))
        self.assertFalse(can_manage_guild(SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=True))))

    def test_command_tree_rejects_dm_and_wrong_configured_guild(self) -> None:
        import discord

        from nycti.bot import NyctiCommandTree

        app = discord.InteractionType.application_command
        cases = (
            ("wrong guild", 999, app, False, "This bot is configured for a different server."),
            ("dm", None, app, False, "This command only works in a server channel."),
            ("configured guild", 123, app, True, None),
        )
        for name, guild_id, kind, allowed, notice in cases:
            with self.subTest(name):
                tree = object.__new__(NyctiCommandTree)
                tree.client = SimpleNamespace(settings=SimpleNamespace(discord_guild_id=123))
                response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock())
                interaction = SimpleNamespace(guild_id=guild_id, type=kind, response=response)
                self.assertEqual(allowed, asyncio.run(tree.interaction_check(interaction)))
                if notice is None:
                    response.send_message.assert_not_awaited()
                else:
                    self.assertEqual(notice, response.send_message.await_args.args[0])

        with self.subTest("wrong guild autocomplete"):
            tree = object.__new__(NyctiCommandTree)
            tree.client = SimpleNamespace(settings=SimpleNamespace(discord_guild_id=123))
            response = SimpleNamespace(is_done=lambda: False, autocomplete=AsyncMock())
            interaction = SimpleNamespace(guild_id=999, type=discord.InteractionType.autocomplete, response=response)
            self.assertFalse(asyncio.run(tree.interaction_check(interaction)))
            response.autocomplete.assert_awaited_once_with([])

    def test_interaction_check_429_opens_cooldown_without_retry(self) -> None:
        import discord

        from nycti.bot import NyctiCommandTree

        breaker = _breaker()
        tree = object.__new__(NyctiCommandTree)
        tree.client = SimpleNamespace(settings=SimpleNamespace(discord_guild_id=123))
        response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock(side_effect=_RateLimit()))
        interaction = SimpleNamespace(
            guild_id=999, type=discord.InteractionType.application_command, response=response,
        )

        with patch("nycti.bot.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker):
            self.assertFalse(asyncio.run(tree.interaction_check(interaction)))

        self.assertTrue(breaker.is_open)
        response.send_message.assert_awaited_once()

    def test_message_handling_ignores_other_guilds_when_configured(self) -> None:
        from nycti.bot import NyctiBot

        bot = _pipeline_bot()
        message = _pipeline_message(guild=SimpleNamespace(id=999))

        asyncio.run(NyctiBot.on_message(bot, message))
        bot._invocation_policy.reason_for.assert_not_awaited()
        bot._remember_observed_members.assert_not_awaited()

        message.guild.id = 123
        asyncio.run(NyctiBot.on_message(bot, message))
        bot._remember_observed_members.assert_awaited_once_with(message)
        bot._invocation_policy.reason_for.assert_awaited_once_with(message, bot_user=bot.user)

    def test_message_cooldown_skips_member_writes_and_addressedness_model(self) -> None:
        from nycti.bot import NyctiBot

        breaker = _breaker(tripped=True)
        bot = _pipeline_bot()

        with patch("nycti.discord.message_pipeline.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker):
            asyncio.run(NyctiBot.on_message(bot, _pipeline_message()))

        bot._remember_observed_members.assert_not_awaited()
        bot._invocation_policy.reason_for.assert_not_awaited()

    def test_active_request_notice_429_opens_cooldown(self) -> None:
        from nycti.bot import NyctiBot

        breaker = _breaker()
        bot = _pipeline_bot(
            InvocationReason.MENTION, _active_requests=ActiveRequestRegistry(),
        )
        message = _pipeline_message(reply=AsyncMock(side_effect=_RateLimit()))

        async def busy():
            key = (message.channel.id, message.author.id)
            task = asyncio.create_task(bot._active_requests.run(key, asyncio.sleep(30)))
            await asyncio.sleep(0)
            await NyctiBot.on_message(bot, message)
            await bot._active_requests.close()
            with self.assertRaises(asyncio.CancelledError):
                await task

        with _pipeline_patches(breaker):
            asyncio.run(busy())

        self.assertTrue(breaker.is_open)
        message.reply.assert_awaited_once()

    def test_initial_typing_429_aborts_before_progress_and_context(self) -> None:
        from nycti.bot import NyctiBot

        breaker = _breaker()
        context_collector = SimpleNamespace(build_message_context_with_members=AsyncMock())
        bot = _pipeline_bot(
            InvocationReason.MENTION,
            _active_requests=ActiveRequestRegistry(),
            _message_context_collector=context_collector,
        )

        async def trip_typing(_channel) -> None:
            breaker.record_exception(_RateLimit())

        progress_patch = patch("nycti.discord.message_pipeline.DiscordResponseProgress")
        with _pipeline_patches(breaker, patch("nycti.discord.message_pipeline._try_send_typing_once", side_effect=trip_typing)):
            with progress_patch as progress_factory:
                asyncio.run(NyctiBot.on_message(bot, _pipeline_message()))

        progress_factory.assert_not_called()
        context_collector.build_message_context_with_members.assert_not_awaited()

    def test_context_period_429_aborts_before_llm_and_cleans_progress(self) -> None:
        from nycti.bot import NyctiBot

        breaker = _breaker()
        progress = SimpleNamespace(discard=AsyncMock())
        progress_factory = Mock(return_value=SimpleNamespace(start=Mock(return_value=progress)))
        active_requests = ActiveRequestRegistry()

        async def collect_context(_message, **_kwargs):
            breaker.record_exception(_RateLimit())
            return [], [], [], []

        bot = _pipeline_bot(
            InvocationReason.MENTION,
            _remember_member_objects=AsyncMock(),
            _active_requests=active_requests,
            agent=SimpleNamespace(respond=AsyncMock()),
            _message_context_collector=SimpleNamespace(
                build_message_context_with_members=AsyncMock(side_effect=collect_context)
            ),
        )

        with _pipeline_patches(
            breaker,
            patch("nycti.discord.message_pipeline._try_send_typing_once", new=AsyncMock()),
            patch("nycti.discord.message_pipeline._send_typing_while_pending", new=AsyncMock()),
            patch("nycti.discord.message_pipeline.DiscordResponseProgress", progress_factory),
        ):
            asyncio.run(NyctiBot.on_message(bot, _pipeline_message()))

        bot._remember_member_objects.assert_awaited_once_with(guild_id=123, members=[])
        bot.agent.respond.assert_not_awaited()
        self.assertEqual(len(active_requests), 0)
        progress.discard.assert_awaited_once()

    def test_context_fetch_owns_slot_and_can_be_cancelled(self):
        from nycti.bot import NyctiBot

        async def scenario():
            started = asyncio.Event()

            async def collect(*args, **kwargs):
                started.set()
                await asyncio.Future()

            registry = ActiveRequestRegistry()
            collector = AsyncMock(side_effect=collect)
            bot = _pipeline_bot(
                InvocationReason.MENTION, _active_requests=registry, agent=SimpleNamespace(respond=AsyncMock()),
                _message_context_collector=SimpleNamespace(build_message_context_with_members=collector),
            )
            first, second = _pipeline_message(reply=AsyncMock()), _pipeline_message(id=45, reply=AsyncMock())
            with _pipeline_patches(_breaker()):
                pending = asyncio.create_task(NyctiBot.on_message(bot, first))
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.wait_for(NyctiBot.on_message(bot, second), 1)
                self.assertIn("already have", second.reply.await_args.args[0])
                self.assertTrue(registry.cancel((55, 7)))
                await asyncio.wait_for(pending, 1)
                first.reply.assert_awaited_once_with("Cancelled your active request.", mention_author=False)
            collector.assert_awaited_once()
            bot.agent.respond.assert_not_awaited()
            self.assertFalse(registry.has_active((55, 7)))

        asyncio.run(scenario())

    def test_memory_is_queued_only_after_complete_reply_delivery(self) -> None:
        from nycti.bot import NyctiBot
        from nycti.discord.reply_delivery import DiscordReplyDelivery

        events: list[str] = []
        progress = SimpleNamespace(advance=AsyncMock(), claim=AsyncMock(return_value=None), discard=AsyncMock())

        async def deliver(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            events.append("delivery")
            return DiscordReplyDelivery((), complete=True)

        bot = _pipeline_bot(
            InvocationReason.MENTION,
            _remember_member_objects=AsyncMock(),
            _active_requests=ActiveRequestRegistry(),
            _message_context_collector=SimpleNamespace(
                build_message_context_with_members=AsyncMock(return_value=(["recent context"], [], [], []))
            ),
            agent=SimpleNamespace(respond=AsyncMock(
                return_value=AgentReply("answer", None, StopReason.FINAL_TEXT, "success"))),
            _render_discord_emojis=Mock(side_effect=lambda text, _guild: text),
            _background_memory_writer=SimpleNamespace(schedule=Mock(side_effect=lambda **_: events.append("memory"))),
            _background_procedure_learner=SimpleNamespace(schedule_from_metrics=Mock()),
            _latency_debug_enabled_users=set(),
            _memory_debug_enabled_users=set(),
            _thinking_enabled_users=set(),
            _depth_preferences={},
        )
        message = _pipeline_message(
            content="I follow NVDA.",
            author=SimpleNamespace(bot=False, id=7, display_name="User", global_name=None, name="user"),
            mentions=[],
        )

        with (
            patch("nycti.discord.message_pipeline.send_message_reply_chunks", side_effect=deliver),
            patch("nycti.discord.message_pipeline.clean_trigger_content", return_value="I follow NVDA."),
            patch("nycti.discord.message_pipeline._try_send_typing_once", new=AsyncMock()),
            patch("nycti.discord.message_pipeline._send_typing_while_pending", new=AsyncMock()),
            patch(
                "nycti.discord.message_pipeline.DiscordResponseProgress",
                return_value=SimpleNamespace(start=Mock(return_value=progress)),
            ),
        ):
            asyncio.run(NyctiBot.on_message(bot, message))

        self.assertEqual(["delivery", "memory"], events)
        bot._background_memory_writer.schedule.assert_called_once_with(
            guild_id=123, channel_id=55, user_id=7, source_message_id=44, current_message="I follow NVDA.",
            recent_context="recent context", correction_context=False,
        )
        bot._background_procedure_learner.schedule_from_metrics.assert_called_once_with(
            guild_id=123, channel_id=55, user_id=7, source_message_id=44, request_text="I follow NVDA.",
            metrics=None,
        )

    def test_bad_bot_shortcut_requires_an_accepted_invocation(self) -> None:
        from nycti.bot import NyctiBot

        cases = (
            ("unaddressed does not bypass policy", None, "bad bot", False),
            ("accepted reply", InvocationReason.REPLY, "bad bot: stale answer", True),
        )
        for name, reason, content, handled in cases:
            with self.subTest(name):
                bot = _pipeline_bot(reason, _handle_bad_bot_feedback=AsyncMock(return_value=True))
                message = SimpleNamespace(author=SimpleNamespace(bot=False), guild=SimpleNamespace(id=123),
                                          content=content)
                asyncio.run(NyctiBot.on_message(bot, message))
                if handled:
                    bot._handle_bad_bot_feedback.assert_awaited_once_with(message)
                else:
                    bot._handle_bad_bot_feedback.assert_not_awaited()

    def test_plsfix_requires_an_explicit_exact_admin_id(self) -> None:
        from nycti.bot import NyctiBot

        cases = (("unset admin", None, False, "disabled"), ("other admin", 7, False, "admin-only"),
                 ("exact admin", 42, True, "Captured"))
        for name, admin_id, sends, notice in cases:
            with self.subTest(name):
                message = _plsfix_message()
                with patch("nycti.bot.send_plsfix_diagnostics", new=AsyncMock(return_value=True)) as send:
                    asyncio.run(NyctiBot._handle_plsfix_request(_plsfix_bot(admin_id), message, "plsfix"))
                self.assertEqual(1 if sends else 0, send.await_count)
                self.assertIn(notice, message.reply.await_args.args[0])

    def test_plsfix_does_not_send_status_after_diagnostic_429(self) -> None:
        from nycti.bot import NyctiBot

        breaker = _breaker()
        message = _plsfix_message()

        async def trip_rate_limit(*_args, **_kwargs) -> bool:
            breaker.record_exception(_RateLimit())
            return False

        with (
            patch("nycti.bot.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker),
            patch("nycti.bot.send_plsfix_diagnostics", side_effect=trip_rate_limit),
        ):
            asyncio.run(NyctiBot._handle_plsfix_request(_plsfix_bot(42), message, "plsfix"))

        message.reply.assert_not_awaited()

    def test_format_ping_message_rounds_and_clamps_latency(self) -> None:
        for name, latency, expected in (("rounds to ms", 0.1234, "Pong! `123 ms`"),
                                        ("clamps negative", -1.0, "Pong! `0 ms`")):
            with self.subTest(name):
                self.assertEqual(format_ping_message(latency), expected)

    def test_typing_heartbeat_repeats_until_done_event(self) -> None:
        try:
            from nycti.discord import progress as bot_module
            from nycti.discord.progress import _send_typing_while_pending
        except ModuleNotFoundError as exc:
            self.skipTest(f"Optional bot runtime dependency is not installed: {exc.name}")

        class FakeChannel:
            def __init__(self) -> None:
                self.typing_calls = 0

            async def trigger_typing(self) -> None:
                self.typing_calls += 1

        async def run_test() -> int:
            channel = FakeChannel()
            done = asyncio.Event()
            with patch.object(bot_module, "TYPING_HEARTBEAT_SECONDS", 0.01):
                task = asyncio.create_task(_send_typing_while_pending(channel, done))
                await asyncio.sleep(0.025)
                done.set()
                await asyncio.wait_for(task, timeout=1)
            return channel.typing_calls

        self.assertGreaterEqual(asyncio.run(run_test()), 2)

    def test_typing_is_suppressed_during_discord_cooldown(self) -> None:
        try:
            from nycti.discord.progress import _try_send_typing_once
        except ModuleNotFoundError as exc:
            self.skipTest(f"Optional bot runtime dependency is not installed: {exc.name}")

        channel = SimpleNamespace(trigger_typing=AsyncMock())
        with patch("nycti.discord.progress.DISCORD_OUTBOUND_CIRCUIT_BREAKER", _breaker(tripped=True)):
            asyncio.run(_try_send_typing_once(channel))

        channel.trigger_typing.assert_not_awaited()

    def test_command_tree_429_opens_cooldown_without_default_traceback(self) -> None:
        try:
            from nycti.bot import NyctiCommandTree
        except ModuleNotFoundError as exc:
            self.skipTest(f"Optional bot runtime dependency is not installed: {exc.name}")

        breaker = _breaker()
        interaction = SimpleNamespace(command=SimpleNamespace(name="reset"))
        wrapped_error = SimpleNamespace(original=_RateLimit())

        with patch("nycti.bot.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker):
            asyncio.run(NyctiCommandTree.on_error(SimpleNamespace(), interaction, wrapped_error))

        self.assertTrue(breaker.is_open)

    def test_progress_message_is_edited_into_final_reply(self) -> None:
        from nycti.bot import NyctiBot

        progress_message = SimpleNamespace(edit=AsyncMock())
        progress_message.edit.return_value = progress_message
        source_message = SimpleNamespace(reply=AsyncMock(), channel=SimpleNamespace(send=AsyncMock()))
        progress = SimpleNamespace(mark_resolved=Mock())
        bot = object.__new__(NyctiBot)

        sent = asyncio.run(send_message_reply_chunks(
            bot, source_message, "Final answer.", progress_message=progress_message, progress=progress,
        ))

        source_message.reply.assert_not_awaited()
        progress_message.edit.assert_awaited_once()
        edit_kwargs = progress_message.edit.await_args.kwargs
        self.assertEqual("Final answer.", edit_kwargs["content"])
        allowed_mentions = edit_kwargs["allowed_mentions"]
        self.assertFalse(allowed_mentions.everyone)
        self.assertFalse(allowed_mentions.roles)
        self.assertFalse(allowed_mentions.users)
        progress.mark_resolved.assert_called_once_with()
        self.assertEqual((progress_message,), sent.messages)
        self.assertTrue(sent.complete)

    def test_user_mention_reply_is_sent_fresh_and_can_ping_only_users(self) -> None:
        from nycti.bot import NyctiBot

        progress_message = SimpleNamespace(delete=AsyncMock(), edit=AsyncMock())
        sent_message = SimpleNamespace(id=77)
        source_message = SimpleNamespace(
            reply=AsyncMock(return_value=sent_message), channel=SimpleNamespace(send=AsyncMock()),
        )
        progress = SimpleNamespace(mark_resolved=Mock())
        bot = object.__new__(NyctiBot)
        bot._connection = SimpleNamespace(user=SimpleNamespace(id=999))

        sent = asyncio.run(send_message_reply_chunks(
            bot, source_message, "<@123> the build is ready. <@999> should not ping itself.",
            progress_message=progress_message, progress=progress,
        ))

        progress_message.delete.assert_awaited_once_with()
        progress_message.edit.assert_not_awaited()
        source_message.reply.assert_awaited_once()
        reply_kwargs = source_message.reply.await_args.kwargs
        self.assertFalse(reply_kwargs["mention_author"])
        allowed_mentions = reply_kwargs["allowed_mentions"]
        self.assertFalse(allowed_mentions.everyone)
        self.assertFalse(allowed_mentions.roles)
        self.assertEqual([123], [user.id for user in allowed_mentions.users])
        progress.mark_resolved.assert_called_once_with()
        self.assertEqual((sent_message,), sent.messages)
        self.assertTrue(sent.complete)

    def test_format_error_debug_message_sanitizes_and_includes_metadata(self) -> None:
        try:
            from nycti.error_debug import format_error_debug_message
        except ModuleNotFoundError as exc:
            self.skipTest(f"Optional bot runtime dependency is not installed: {exc.name}")

        message = format_error_debug_message(
            kind="provider_recovery", source_channel_id=123, source_message_id=456, source_user_id=789,
            source_message_url="https://discord.com/channels/1/123/456",
            detail="native tool request was rejected ``` secret fence",
            metrics={"active_chat_model": "model-a", "native_tool_fallback_count": 1, "exposed_tools": "web_search"},
        )

        for expected in ("nycti_error_debug", "type: provider_recovery", "source_message_id: 456",
                         "active_chat_model: model-a"):
            self.assertIn(expected, message)
        self.assertNotIn("native_tool_fallback_count", message)
        self.assertNotIn("``` secret fence", message)

    def test_plsfix_request_detection_accepts_discord_style_phrases(self) -> None:
        try:
            from nycti.diagnostics import is_plsfix_request
        except ModuleNotFoundError as exc:
            self.skipTest(f"Optional bot runtime dependency is not installed: {exc.name}")

        for text, expected in (("plsfix", True), ("nycti pls fix this", True), ("please fix", True),
                               ("can you fix this answer?", False)):
            with self.subTest(text=text):
                self.assertEqual(expected, is_plsfix_request(text))

    def test_bad_bot_feedback_handler_replies_for_each_lookup_outcome(self) -> None:
        cases = (
            ("logs recent response without llm", True, True, 1, "Logged that response for review."),
            ("missing recent reply", False, True, 0,
             "I couldn't find that reply. Reply directly to a Nycti message from the last 24 hours."),
            ("debug delivery failure", True, False, 1,
             "I found that response, but couldn't send its diagnostics to the debug channel."),
        )
        for name, with_snapshot, delivered, send_count, expected in cases:
            with self.subTest(name):
                bot = _feedback_bot(with_snapshot=with_snapshot)
                message = SimpleNamespace(
                    id=11, content="bad bot", jump_url="https://discord.com/channels/1/2/11",
                    channel=SimpleNamespace(id=2), guild=SimpleNamespace(id=1), author=SimpleNamespace(id=5),
                    reference=SimpleNamespace(message_id=10), reply=AsyncMock(),
                )
                with patch("nycti.feedback.send_bad_bot_feedback", new=AsyncMock(return_value=delivered)) as send:
                    handled = asyncio.run(bot._handle_bad_bot_feedback(message))
                self.assertTrue(handled)
                self.assertEqual(send_count, send.await_count)
                message.reply.assert_awaited_once_with(expected, mention_author=False)

    def test_send_error_debug_message_attaches_payload_file(self) -> None:
        try:
            from nycti.error_debug import send_error_debug_message
        except ModuleNotFoundError as exc:
            self.skipTest(f"Optional bot runtime dependency is not installed: {exc.name}")

        channel = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(get_channel=Mock(return_value=channel))

        delivered = asyncio.run(send_error_debug_message(
            bot, channel_id=123, content="debug", attachment_text='{"messages":[]}',
            attachment_filename="request.json",
        ))

        self.assertTrue(delivered)
        channel.send.assert_awaited_once()
        self.assertEqual(channel.send.await_args.args[0], "debug")
        self.assertEqual(getattr(channel.send.await_args.kwargs["file"], "filename"), "request.json")

    def test_error_debug_send_is_suppressed_during_discord_cooldown(self) -> None:
        try:
            from nycti.error_debug import send_error_debug_message
        except ModuleNotFoundError as exc:
            self.skipTest(f"Optional bot runtime dependency is not installed: {exc.name}")

        bot = SimpleNamespace(get_channel=Mock())
        with patch("nycti.error_debug.DISCORD_OUTBOUND_CIRCUIT_BREAKER", _breaker(tripped=True)):
            delivered = asyncio.run(send_error_debug_message(bot, channel_id=123, content="debug"))

        self.assertFalse(delivered)
        bot.get_channel.assert_not_called()

    def test_extract_image_attachment_urls_filters_non_images_and_limits_count(self) -> None:
        attachments = [
            SimpleNamespace(content_type="image/png", filename="chart.png", url="https://cdn.example.com/a.png"),
            SimpleNamespace(content_type="text/plain", filename="notes.txt", url="https://cdn.example.com/notes.txt"),
            SimpleNamespace(content_type="", filename="photo.jpeg", url="https://cdn.example.com/b.jpeg"),
            SimpleNamespace(content_type="image/webp", filename="meme.webp", url="https://cdn.example.com/c.webp"),
            SimpleNamespace(content_type="image/gif", filename="clip.gif", url="https://cdn.example.com/d.gif"),
        ]
        self.assertEqual(
            extract_image_attachment_urls(attachments),
            ["https://cdn.example.com/a.png", "https://cdn.example.com/b.jpeg", "https://cdn.example.com/c.webp"],
        )

    def test_build_multimodal_user_content_wraps_text_and_images(self) -> None:
        content = build_multimodal_user_content("look at this chart", ["https://cdn.example.com/chart.png"])
        self.assertIsInstance(content, list)
        assert isinstance(content, list)
        self.assertEqual(content[0], {"type": "text", "text": "look at this chart"})
        self.assertEqual(content[1], {"type": "image_url", "image_url": {"url": "https://cdn.example.com/chart.png"}})

    def test_should_include_images_in_chat_request(self) -> None:
        chart = ["https://cdn.example.com/chart.png"]
        cases = (
            ("chat model when no vision model", chart,
             dict(vision_model=None, vision_context_block=NO_IMAGE_ANALYSIS), True),
            ("skips chat model when vision prepass succeeds", chart,
             dict(vision_model="gpt-4.1-mini-vision", vision_context_block="image 1 shows a green chart"), False),
            ("avoids prepass for same model", chart,
             dict(vision_model="gpt-5.6-luna", chat_model="GPT-5.6-Luna", vision_context_block=NO_IMAGE_ANALYSIS),
             True),
            ("failed prepass stays text only", chart,
             dict(vision_model="https://clarifai.com/moonshotai/chat-completion/models/Kimi-K2_5",
                  chat_model="gpt-5.6-terra", vision_context_block=IMAGE_ANALYSIS_UNAVAILABLE), False),
            ("requires images", [], dict(vision_model=None, vision_context_block=NO_IMAGE_ANALYSIS), False),
        )
        for name, urls, kwargs, expected in cases:
            with self.subTest(name):
                self.assertEqual(expected, should_include_images_in_chat_request(urls, **kwargs))

    def test_parse_discord_message_links(self) -> None:
        cases = (
            ("extracts same guild links",
             "look at this https://discord.com/channels/123/456/789 and "
             "https://canary.discord.com/channels/123/456/790", [(456, 789), (456, 790)]),
            ("ignores other guilds and dedupes",
             "https://discord.com/channels/999/456/789 https://discord.com/channels/123/456/789 "
             "https://discord.com/channels/123/456/789", [(456, 789)]),
        )
        for name, text, expected in cases:
            with self.subTest(name):
                self.assertEqual(parse_discord_message_links(text, guild_id=123), expected)

    def test_format_help_message_mentions_core_commands_and_tips(self) -> None:
        help_page_one = format_help_message(1)
        help_page_two = format_help_message(2)
        for expected in ("/help page:<1-2>", "/ping", "/depth [mode:<quick|grounded|deep|auto>]",
                         "/benchmark suite|failures|trace", "/cancel", "/logs [period:<day|week|custom>] [hours]",
                         "/memories [userid:<id>]", "/memory enable:<true|false>", "/memory forget:<id>"):
            self.assertIn(expected, help_page_one)
        self.assertIn("ask naturally", help_page_two)
        self.assertNotIn("fast search", help_page_two)
        self.assertIn("plsfix", help_page_two)
        self.assertTrue(all(len(page) <= 2000 for page in (help_page_one, help_page_two)))

    def test_format_latency_debug_block_contains_expected_keys(self) -> None:
        block = format_latency_debug_block(
            {
                "chat_model": "gpt-4.1-mini",
                "vision_model": "gpt-4.1-vision",
                "active_chat_model": "gpt-4.1-vision",
                "memory_model": "gpt-4.1-nano",
                "chat_prompt_tokens": 1200,
                "chat_completion_tokens": 300,
                "chat_total_tokens": 1500,
                "end_to_end_ms": 1000,
                "context_fetch_ms": 40,
                "ctx_recent_ms": 18,
                "channel_context_mode": "summary",
                "channel_context_multiplier": 2,
                "channel_context_status": "ok",
                "channel_context_fetch_count": 1,
                "channel_context_fetch_ms": 35,
                "channel_context_summary_tokens": 220,
                "memory_retrieval_ms": 30,
                "vision_summary_ms": 55,
                "native_tool_fallback_count": 1,
                "provider_recovery_notice": "native tool request was rejected; switched to plain/XML tool fallback",
                "tool_call_count": 3,
                "market_data_provider": "twelvedata",
                "stock_quote_symbols": "SPX, ES",
                "stock_quote_symbol_count": 2,
                "stock_quote_status": "mixed",
                "stock_quote_error": "Market quote for `SPX` failed because the Twelve Data request failed.",
                "stock_quote_count": 1,
                "stock_quote_ms": 45,
                "price_history_symbol": "SPY",
                "price_history_interval": "1day",
                "price_history_status": "ok",
                "price_history_error": "",
                "price_history_count": 1,
                "price_history_ms": 32,
                "web_search_query_count": 2,
                "web_search_ms": 120,
                "duplicate_tool_call_count": 1,
                "chat_empty_turn_count": 1,
                "chat_empty_turn_feature": "chat_reply",
                "chat_empty_final_count": 1,
                "chat_final_failure_count": 1,
                "chat_final_failure_reason": "empty",
                "chat_final_failure_error": "RuntimeError: provider unavailable",
                "chat_final_raw_output_kind": "tavily_dump",
                "chat_llm_ms": 800,
                "chat_usage_write_ms": 5,
                "chat_commit_ms": 10,
                "reply_generation_ms": 900,
                "agent_run_id": "run-123",
                "agent_model_turn_count": 2,
                "agent_tool_call_count": 3,
                "agent_stop_reason": "final_text",
            }
        )
        expected_lines = (
            "latency_debug_ms", "chat_model: gpt-4.1-mini", "vision_model: gpt-4.1-vision",
            "active_chat_model: gpt-4.1-vision", "memory_model: gpt-4.1-nano", "chat_prompt_tokens: 1200",
            "chat_completion_tokens: 300", "chat_total_tokens: 1500", "chat_tokens_per_s: 375.0",
            "end_to_end_ms: 1000", "ctx_recent_ms: 18", "channel_context_mode: summary",
            "channel_context_multiplier: 2", "channel_context_status: ok", "channel_context_summary_tokens: 220",
            "vision_summary_ms: 55",
            "provider_recovery_notice: native tool request was rejected; switched to plain/XML tool fallback",
            "tool_call_count: 3", "market_data_provider: twelvedata", "stock_quote_symbols: SPX, ES",
            "stock_quote_symbol_count: 2", "stock_quote_status: mixed",
            "stock_quote_error: Market quote for `SPX` failed because the Twelve Data request failed.",
            "stock_quote_count: 1", "price_history_symbol: SPY", "price_history_interval: 1day",
            "price_history_status: ok", "price_history_count: 1", "web_search_query_count: 2",
            "duplicate_tool_call_count: 1", "chat_empty_turn_count: 1", "chat_empty_turn_feature: chat_reply",
            "chat_empty_final_count: 1", "chat_final_failure_count: 1", "chat_final_failure_reason: empty",
            "chat_final_failure_error: RuntimeError: provider unavailable",
            "chat_final_raw_output_kind: tavily_dump", "agent_run_id: run-123", "agent_model_turn_count: 2",
            "agent_tool_call_count: 3", "agent_stop_reason: final_text", "memory_extraction: background",
        )
        for line in expected_lines:
            with self.subTest(line=line):
                self.assertIn(line, block)
        self.assertNotIn("native_tool_fallback_count", block)

    def test_format_memory_debug_block_contains_retrieved_memories(self) -> None:
        block = format_memory_debug_block(
            memory_enabled=True, memory_retrieval_ms=24, embedding_model="text-embedding-3-large",
            embedding_api_key_mode="separate-configured", embedding_base_url_mode="openai-default",
            memories=[
                SimpleNamespace(category="plan", summary="Wants to get a job at Optiver"),
                SimpleNamespace(category="preference", summary="Prefers lowercase MemberC"),
            ],
        )
        for expected in ("memory_debug", "memory_enabled: yes", "memory_retrieval_ms: 24",
                         "embedding_model: text-embedding-3-large", "embedding_api_key: separate-configured",
                         "embedding_base_url: openai-default", "retrieved_memory_count: 2",
                         "[fact/active/plan] Wants to get a job at Optiver"):
            self.assertIn(expected, block)

    def test_append_debug_block_trims_only_when_limited(self) -> None:
        reply = "x" * 1900
        debug_block = "```text\nsample\n```"
        with self.subTest("trims reply to limit"):
            merged = append_debug_block(reply, debug_block, limit=1900)
            self.assertLessEqual(len(merged), 1900)
            self.assertIn("sample", merged)
        with self.subTest("can skip trimming"):
            merged = append_debug_block(reply, debug_block, limit=None)
            self.assertGreater(len(merged), 1900)
            self.assertTrue(merged.endswith(debug_block))

    def test_split_message_chunks_keeps_all_content(self) -> None:
        text = ("alpha\n\n" + ("x" * 1500) + "\n\n" + ("y" * 1500)).strip()
        chunks = split_message_chunks(text, limit=1900)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 1900 for chunk in chunks))
        self.assertEqual("".join(chunk.replace("\n\n", "") for chunk in chunks), text.replace("\n\n", ""))

    def test_think_block_parsing(self) -> None:
        cases = (
            ("strip removes reasoning wrapper", strip_think_blocks,
             "<think>internal reasoning</think>\n\nmorning MemberC! :wave:", "morning MemberC! :wave:"),
            ("strip handles missing blocks", strip_think_blocks, "hello", "hello"),
            ("extract collects multiple blocks", extract_think_content,
             "<think>first</think>\nhello\n<think>second</think>", ["first", "second"]),
        )
        for name, func, text, expected in cases:
            with self.subTest(name):
                self.assertEqual(func(text), expected)

    def test_format_thinking_block_quotes_reasoning(self) -> None:
        block = format_thinking_block(["step one", "step two"])
        self.assertIn("-# reasoning", block)
        self.assertIn("> step one", block)
        self.assertIn("> step two", block)

    def test_normalize_discord_tables(self) -> None:
        with self.subTest("wraps markdown table in code block"):
            text = "| Name | Revenue |\n| --- | --- |\n| NVDA | $39.3B |\n| AMD | $7.7B |"
            normalized = normalize_discord_tables(text)
            self.assertTrue(normalized.startswith("```text\n"))
            self.assertIn("Name | Revenue", normalized)
            self.assertIn("NVDA | $39.3B", normalized)
            self.assertIn("-+-", normalized)
        with self.subTest("leaves normal text unchanged"):
            text = "Revenue was strong.\nGuidance was mixed."
            self.assertEqual(normalize_discord_tables(text), text)

    def test_normalize_discord_math_wraps_display_blocks(self) -> None:
        cases = (
            ("latex display block",
             "Two-tailed probability:\n\n\\[\nP(|Z|>20) \\approx 5.6 \\times 10^{-89}\n\\]",
             "Two-tailed probability:\n\n```text\nP(|Z|>20) \\approx 5.6 \\times 10^{-89}\n```"),
            ("dollar display block", "$$\nP(Z>20) = 2.8e-89\n$$", "```text\nP(Z>20) = 2.8e-89\n```"),
        )
        for name, text, expected in cases:
            with self.subTest(name):
                self.assertEqual(normalize_discord_math(text), expected)

    def test_render_custom_emoji_aliases(self) -> None:
        cases = (
            ("replaces known aliases", "this is scuffed :pepebeat: and funny :kekw:",
             {"pepebeat": "<:pepebeat:111>", "kekw": "<:kekw:222>"},
             "this is scuffed <:pepebeat:111> and funny <:kekw:222>"),
            ("leaves unknown aliases", "hmm :unknown:", {"pepeww": "<:pepeww:333>"}, "hmm :unknown:"),
            ("repairs unknown native ids by known name", "static <:kekw:111> animated <a:kekw:222> alias :kekw:",
             {"kekw": "<:kekw:333>"}, "static <:kekw:333> animated <:kekw:333> alias <:kekw:333>"),
            ("matches name case insensitively", "hmm :FatFrogHmm:", {"fatfroghmm": "<:fatfroghmm:444>"},
             "hmm <:fatfroghmm:444>"),
        )
        for name, text, aliases, expected in cases:
            with self.subTest(name):
                self.assertEqual(expected, render_custom_emoji_aliases(text, aliases))

    def test_bot_renders_any_available_guild_emoji_alias(self) -> None:
        from nycti.bot import NyctiBot

        class _Emoji:
            name = "fatfroghmm"
            available = True

            def __str__(self) -> str:
                return "<:fatfroghmm:444>"

        bot = object.__new__(NyctiBot)
        guild = SimpleNamespace(emojis=[_Emoji()])
        rendered = NyctiBot._render_discord_emojis(bot, "let me think :fatfroghmm:", guild)
        self.assertEqual("let me think <:fatfroghmm:444>", rendered)

    def test_format_current_date_contexts(self) -> None:
        cases = (
            ("datetime includes localized time", format_current_datetime_context,
             datetime(2026, 3, 19, 20, 34, 56, tzinfo=timezone.utc), "America/Los_Angeles",
             "Thursday, March 19, 2026 at 1:34 PM PDT"),
            ("date uses words without time", format_current_date_context,
             datetime(2026, 7, 10, 20, 34, 56, tzinfo=timezone.utc), "America/Chicago", "Friday, July 10, 2026"),
        )
        for name, func, now, tz_name, expected in cases:
            with self.subTest(name):
                self.assertEqual(func(now, tz_name), expected)

    def test_format_discord_message_link_uses_guild_channel_and_message_ids(self) -> None:
        link = format_discord_message_link(guild_id=123, channel_id=456, message_id=789)
        self.assertEqual(link, "https://discord.com/channels/123/456/789")

    def test_format_reminder_list(self) -> None:
        cases = (
            ("renders jump link", 12, 321, "check NVDA earnings", dict(timezone_name="America/Los_Angeles"),
             ("`12`", "check NVDA earnings", "https://discord.com/channels/123/456/321")),
            ("can include owner and channel", 13, None, "roll the calls",
             dict(timezone_name="UTC", include_owner=True), ("<@789>", "<#456>")),
        )
        for name, reminder_id, source_id, text, kwargs, expected in cases:
            with self.subTest(name):
                reminder = SimpleNamespace(
                    id=reminder_id, guild_id=123, channel_id=456, user_id=789, source_message_id=source_id,
                    remind_at=datetime(2026, 3, 20, 20, 0, tzinfo=timezone.utc), reminder_text=text,
                )
                rendered = format_reminder_list([reminder], **kwargs)
                for fragment in expected:
                    self.assertIn(fragment, rendered)

    def test_format_channel_alias_list_renders_aliases(self) -> None:
        alias = SimpleNamespace(alias="alerts", channel_id=456)
        self.assertEqual(format_channel_alias_list([alias]), "`alerts` -> <#456> (`456`)")

    def test_parse_json_object_payload(self) -> None:
        cases = (
            ("handles embedded json", 'noise {"query": "latest nvda earnings"} trailing',
             {"query": "latest nvda earnings"}),
            ("rejects non object", '["latest nvda earnings"]', None),
        )
        for name, text, expected in cases:
            with self.subTest(name):
                self.assertEqual(expected, parse_json_object_payload(text))


if __name__ == "__main__":
    unittest.main()
