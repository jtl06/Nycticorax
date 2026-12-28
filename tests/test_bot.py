import asyncio
import unittest
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import discord

from tool_fakes import tool_outcome
from nycti.discord.reply_delivery import DiscordReplyDelivery, send_message_reply_chunks

from nycti.request_control import ActiveRequestRegistry
from nycti.llm.payloads import parse_json_object_payload
from nycti.agent import Agent, AgentRequest
from nycti.context_assembly import AssembledContext
from nycti.replay import BENCHMARK_USER_ID, ReplayRequest
from nycti_benchmarks.discord_context import build_isolated_benchmark_context
from nycti.chat.contracts import AgentReply, AnswerProfile, EvidenceMode, StopReason
from nycti.chat.run_state import AgentRun
from nycti.chat.tool_io import ToolExecutionResult, ToolStatus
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
    format_discord_message_link,
    format_current_datetime_context,
    format_latency_debug_block,
    format_memory_debug_block,
    format_ping_message,
    format_reminder_list,
    format_thinking_block,
    normalize_discord_math,
    normalize_discord_tables,
    render_custom_emoji_aliases,
    should_include_images_in_chat_request,
    split_message_chunks,
    strip_think_blocks,
)
from nycti.bot import NyctiBot, NyctiCommandTree
from nycti.diagnostics import is_plsfix_request
from nycti.discord.common import can_manage_guild
from nycti.discord.message_pipeline import select_human_mentioned_user_ids
from nycti.discord.progress import _send_typing_while_pending, _try_send_typing_once
from nycti.discord.rate_limits import DiscordRateLimitCircuitBreaker
from nycti.error_debug import format_error_debug_message, send_error_debug_message
from nycti.feedback import ResponseDiagnostics, ResponseDiagnosticSnapshot
from nycti.procedures import BackgroundProcedureLearner


def _test_agent():
    async def answer(request, **kwargs):
        return AgentReply("benchmark answer", kwargs["metrics"], StopReason.FINAL_TEXT, "success"), []

    return Agent(
        settings=SimpleNamespace(openai_chat_model="test-chat", openai_memory_model="test-memory",
                                 openai_vision_model=None, channel_context_limit=10, discord_admin_user_id=None),
        database=SimpleNamespace(session=Mock()),
        context_builder=SimpleNamespace(memory_service=None, resolve_members=AsyncMock(), prepare=AsyncMock()),
        vision=SimpleNamespace(), orchestrator=SimpleNamespace(run=AsyncMock(side_effect=answer)),
        emoji_prompt=Mock(return_value=""),
    )


class _RateLimit(Exception):
    status = 429


def _breaker(*, tripped: bool = False):
    breaker = DiscordRateLimitCircuitBreaker(default_cooldown_seconds=60)
    if tripped:
        breaker.record_exception(_RateLimit())
    return breaker


def _core_bot(**overrides):
    commands: dict[str, object] = {}
    tree = SimpleNamespace(
        commands=commands, add_command=lambda *_args, **_kwargs: None,
        command=lambda *, name, **_kwargs: lambda callback: commands.setdefault(name, callback),
    )
    fields = dict(
        tree=tree, latency=0.1, _depth_preferences={}, _latency_debug_enabled_users=set(),
        _memory_debug_enabled_users=set(), _thinking_enabled_users=set(),
    )
    fields.update(overrides)
    bot = SimpleNamespace(**fields)
    register_core_commands(bot)
    return bot, tree


def _interaction(**fields):
    return SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()), **fields)


def _command_tree():
    tree = object.__new__(NyctiCommandTree)
    tree.client = SimpleNamespace(settings=SimpleNamespace(discord_guild_id=123))
    return tree


def _pipeline_bot(reason=None, **extra):
    fields = dict(
        settings=SimpleNamespace(discord_guild_id=123, discord_invocation_name="nycti", channel_context_limit=10,
                                 error_debug_channel_id=99, persist_bad_bot_diagnostics=False),
        user=SimpleNamespace(id=9), database=SimpleNamespace(),
        _remember_member_objects=AsyncMock(), _emoji_learner=Mock(),
        emoji_catalog=SimpleNamespace(observe=AsyncMock(), replacements=Mock(return_value={})),
        _invocation_policy=SimpleNamespace(reason_for=AsyncMock(return_value=reason)),
        _active_requests=ActiveRequestRegistry(), _latency_debug_enabled_users=set(),
        _memory_debug_enabled_users=set(), _thinking_enabled_users=set(), _depth_preferences={},
        _message_context_collector=SimpleNamespace(collect=AsyncMock(
            return_value=AssembledContext(lines=["recent context"], message_ids=frozenset({31})))),
        _render_discord_emojis=Mock(side_effect=lambda text, _guild: text),
        _background_memory_writer=Mock(), _background_procedure_learner=Mock(),
    )
    fields.update(extra)
    fields["diagnostics"] = ResponseDiagnostics(fields["database"], debug_channel_id=99)
    return SimpleNamespace(**fields)


def _pipeline_message(**overrides):
    fields = dict(
        id=44, content="hello", author=SimpleNamespace(bot=False, id=7, display_name="User", global_name=None, name="user"),
        guild=SimpleNamespace(id=123), channel=SimpleNamespace(id=55), mentions=[],
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _pipeline_patches(breaker, *extra):
    stack = ExitStack()
    stack.enter_context(patch("nycti.discord.message_pipeline.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker))
    stack.enter_context(patch("nycti.discord.message_pipeline.clean_trigger_content", return_value="hello"))
    for item in extra:
        stack.enter_context(item)
    return stack


def _plsfix_message():
    return SimpleNamespace(
        author=SimpleNamespace(id=42), guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2), id=3,
        jump_url="https://discord.com/channels/1/2/3", reply=AsyncMock(),
    )


def _plsfix_bot(admin_id):
    return SimpleNamespace(
        settings=SimpleNamespace(discord_admin_user_id=admin_id, error_debug_channel_id=9),
        database=SimpleNamespace(),
    )


def _feedback_bot(*, with_snapshot: bool):
    bot = _pipeline_bot(InvocationReason.REPLY)
    bot.settings.discord_guild_id = 1
    if with_snapshot:
        bot.diagnostics.record(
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
        for leaked_field in ("guild_id", "user_id", "user_name", "channel_id", "source_message_id",
                             "mentioned_user_ids", "context_lines", "writes", "progress", "show_think_enabled"):
            with self.subTest(field=leaked_field), self.assertRaises(TypeError):
                ReplayRequest(prompt="test", prepared=context, **{leaked_field: 123})
        request = ReplayRequest(
            prompt="Latest LumenOS release?", prepared=context,
            lines=("[reply depth 1] [2026-07-10 15:29 UTC] MemberA: synthetic reply",),
        )
        reply = asyncio.run(agent.respond(request))
        self.assertEqual("benchmark answer", reply.text)
        self.assertEqual("yes", reply.metrics["benchmark_isolated"])
        agent.database.session.assert_not_called()
        agent.context_builder.prepare.assert_not_awaited()
        agent.emoji_prompt.assert_not_called()
        call = agent.orchestrator.run.await_args.args[0]
        self.assertIsNone(call.scope.guild_id)
        self.assertIsNone(call.scope.channel_id)
        self.assertEqual(BENCHMARK_USER_ID, call.scope.user_id)
        self.assertIsNone(call.scope.source_message_id)
        self.assertEqual(EvidenceMode.CITED, call.evidence_mode)
        rendered_prompt = call.messages[1]["content"]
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
        call = agent.orchestrator.run.await_args.args[0]
        self.assertEqual(EvidenceMode.INTERNAL, call.evidence_mode)

    def test_procedure_learning_queues_only_uncorrected_successful_tool_runs(self) -> None:
        run = AgentRun(messages=[], model_turns=1)
        run.record_outcome(tool_outcome("1", "quote", '{"symbols":["AMD"],"sensitive-key":42}', ToolStatus.OK, "private"))
        run.record_outcome(tool_outcome("2", "web", '{"queries":["secret"]}', ToolStatus.OK, "result"))
        run.record_outcome(tool_outcome("3", "send_msg", "{}", ToolStatus.OK, "excluded"))
        run.record_outcome(tool_outcome("4", "url_extract", "{}", ToolStatus.ERROR, "failed"))
        run.model_turns = 2
        run.record_outcome(tool_outcome("5", "quote", '{"symbols":["IBM"]}', ToolStatus.OK, "private"))
        for corrections, feedback, expected in ((0, False, True), (1, False, False), (0, True, False)):
            with self.subTest(corrections=corrections, feedback=feedback):
                learner = object.__new__(BackgroundProcedureLearner)
                learner.schedule = Mock(return_value=True)
                reply = AgentReply(
                    "answer", None, StopReason.FINAL_TEXT, "success", steps=tuple(run.step_records),
                    run_id=run.run_id, corrections=corrections, procedure_ids=(7,), correction_context=feedback,
                )
                self.assertEqual(expected, learner.schedule_from_reply(
                    guild_id=1, channel_id=2, user_id=3, source_message_id=4,
                    request_text="Why is the market down?", reply=reply,
                ))
                if expected:
                    learner.schedule.assert_called_once_with(
                        guild_id=1, channel_id=2, user_id=3, source_message_id=4, source_run_id=run.run_id,
                        request_text="Why is the market down?", successful_tools=("quote", "web"),
                        selected_procedure_ids=(7,),
                        execution_recipe=("batch 1: quote(symbols) + web(queries)", "batch 2: quote(symbols)"),
                    )
                else:
                    learner.schedule.assert_not_called()

    def test_context_mentions_exclude_nycti_other_bots_and_duplicates(self) -> None:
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
        interaction = _interaction(user=SimpleNamespace(id=42), guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2))

        def run(name, *args):
            asyncio.run(tree.commands[name](interaction, *args))
            return interaction.response.send_message.await_args

        self.assertIn("`grounded`", run("depth", "grounded").args[0])
        self.assertEqual(AnswerProfile.GROUNDED, bot._depth_preferences[42])
        self.assertIn("answer depth: `grounded`", run("depth", None).args[0])
        self.assertIn("Cancelling", run("cancel").args[0])
        bot._active_requests.cancel.assert_called_once_with((2, 42))

        denied = run("reset")
        self.assertIn("Manage Server", denied.args[0])
        self.assertTrue(denied.kwargs["ephemeral"])
        self.assertEqual(AnswerProfile.GROUNDED, bot._depth_preferences[42])
        with patch("nycti.discord.common.can_manage_guild", return_value=True):
            self.assertIn("cleared per-user preferences", run("reset").args[0])
        self.assertEqual({}, bot._depth_preferences)
        self.assertTrue(getattr(tree.commands["reset"], "__discord_app_commands_guild_only__", False))

    def test_reset_rejects_dm_without_clearing_runtime_state(self) -> None:
        bot, tree = _core_bot(
            _depth_preferences={42: AnswerProfile.DEEP}, _latency_debug_enabled_users={42},
            _active_requests=SimpleNamespace(cancel_all=Mock(return_value=1)),
        )
        interaction = _interaction(user=SimpleNamespace(id=42), guild=None)

        asyncio.run(tree.commands["reset"](interaction))

        self.assertEqual({42: AnswerProfile.DEEP}, bot._depth_preferences)
        bot._active_requests.cancel_all.assert_not_called()
        self.assertEqual(
            "This command only works in a server channel.", interaction.response.send_message.await_args.args[0],
        )

    def test_unknown_user_type_cannot_manage_guild(self) -> None:
        self.assertFalse(can_manage_guild(None))
        self.assertFalse(can_manage_guild(SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=True))))

    def test_command_tree_rejects_dm_and_wrong_configured_guild(self) -> None:
        cases = (
            ("wrong guild", 999, "This bot is configured for a different server."),
            ("dm", None, "This command only works in a server channel."),
            ("configured guild", 123, None),
        )
        for name, guild_id, notice in cases:
            with self.subTest(name):
                response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock())
                interaction = SimpleNamespace(
                    guild_id=guild_id, type=discord.InteractionType.application_command, response=response,
                )
                self.assertEqual(notice is None, asyncio.run(_command_tree().interaction_check(interaction)))
                if notice is None:
                    response.send_message.assert_not_awaited()
                else:
                    self.assertEqual(notice, response.send_message.await_args.args[0])

        with self.subTest("wrong guild autocomplete"):
            response = SimpleNamespace(is_done=lambda: False, autocomplete=AsyncMock())
            interaction = SimpleNamespace(guild_id=999, type=discord.InteractionType.autocomplete, response=response)
            self.assertFalse(asyncio.run(_command_tree().interaction_check(interaction)))
            response.autocomplete.assert_awaited_once_with([])

    def test_interaction_check_429_opens_cooldown_without_retry(self) -> None:
        breaker = _breaker()
        response = SimpleNamespace(is_done=lambda: False, send_message=AsyncMock(side_effect=_RateLimit()))
        interaction = SimpleNamespace(guild_id=999, type=discord.InteractionType.application_command, response=response)

        with patch("nycti.bot.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker):
            self.assertFalse(asyncio.run(_command_tree().interaction_check(interaction)))

        self.assertTrue(breaker.is_open)
        response.send_message.assert_awaited_once()

    def test_message_handling_ignores_other_guilds_when_configured(self) -> None:
        bot = _pipeline_bot()
        message = _pipeline_message(guild=SimpleNamespace(id=999), mentions=[SimpleNamespace(id=42)])

        asyncio.run(NyctiBot.on_message(bot, message))
        bot._invocation_policy.reason_for.assert_not_awaited()
        bot._remember_member_objects.assert_not_awaited()
        bot.emoji_catalog.observe.assert_not_awaited()

        message.guild.id = 123
        asyncio.run(NyctiBot.on_message(bot, message))
        bot._remember_member_objects.assert_awaited_once_with(guild_id=123, members=[message.author, *message.mentions])
        bot.emoji_catalog.observe.assert_awaited_once_with(123, message.content)
        bot._emoji_learner.schedule.assert_called_once_with(message)
        bot._invocation_policy.reason_for.assert_awaited_once_with(message, bot_user=bot.user)

    def test_message_cooldown_skips_member_writes_and_addressedness_model(self) -> None:
        breaker = _breaker(tripped=True)
        bot = _pipeline_bot()

        with patch("nycti.discord.message_pipeline.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker):
            asyncio.run(NyctiBot.on_message(bot, _pipeline_message()))

        bot._remember_member_objects.assert_not_awaited()
        bot._invocation_policy.reason_for.assert_not_awaited()

    def test_active_request_notice_429_opens_cooldown(self) -> None:
        breaker = _breaker()
        bot = _pipeline_bot(InvocationReason.MENTION)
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
        breaker = _breaker()
        bot = _pipeline_bot(InvocationReason.MENTION)

        async def trip_typing(_channel) -> None:
            breaker.record_exception(_RateLimit())

        progress_patch = patch("nycti.discord.message_pipeline.DiscordResponseProgress")
        with _pipeline_patches(breaker, patch("nycti.discord.message_pipeline._try_send_typing_once", side_effect=trip_typing)):
            with progress_patch as progress_factory:
                asyncio.run(NyctiBot.on_message(bot, _pipeline_message()))

        progress_factory.assert_not_called()
        bot._message_context_collector.collect.assert_not_awaited()

    def test_context_period_429_aborts_before_llm_and_cleans_progress(self) -> None:
        breaker = _breaker()
        progress = SimpleNamespace(discard=AsyncMock())
        progress_factory = Mock(return_value=SimpleNamespace(start=Mock(return_value=progress)))

        async def collect_context(_message, **_kwargs):
            breaker.record_exception(_RateLimit())
            return AssembledContext()

        bot = _pipeline_bot(InvocationReason.MENTION, agent=SimpleNamespace(respond=AsyncMock()))
        bot._message_context_collector.collect.side_effect = collect_context
        message = _pipeline_message()
        with _pipeline_patches(
            breaker,
            patch("nycti.discord.message_pipeline._try_send_typing_once", new=AsyncMock()),
            patch("nycti.discord.message_pipeline._send_typing_while_pending", new=AsyncMock()),
            patch("nycti.discord.message_pipeline.DiscordResponseProgress", progress_factory),
        ):
            asyncio.run(NyctiBot.on_message(bot, message))

        self.assertEqual(bot._remember_member_objects.await_args_list, [
            call(guild_id=123, members=[message.author]), call(guild_id=123, members=[]),
        ])
        bot.agent.respond.assert_not_awaited()
        self.assertEqual(len(bot._active_requests), 0)
        progress.discard.assert_awaited_once()

    def test_context_fetch_owns_slot_and_can_be_cancelled(self):
        async def scenario():
            started = asyncio.Event()

            async def collect(*args, **kwargs):
                started.set()
                await asyncio.Future()

            bot = _pipeline_bot(InvocationReason.MENTION, agent=SimpleNamespace(respond=AsyncMock()))
            registry = bot._active_requests
            collector = bot._message_context_collector.collect
            collector.side_effect = collect
            first, second = _pipeline_message(reply=AsyncMock()), _pipeline_message(id=45, reply=AsyncMock())
            with _pipeline_patches(_breaker()):
                pending = asyncio.create_task(NyctiBot.on_message(bot, first))
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.wait_for(NyctiBot.on_message(bot, second), 1)
                second.reply.assert_not_awaited()  # Same caller can steer during context assembly.
                attachment = _pipeline_message(id=46, attachments=[object()], reply=AsyncMock())
                await NyctiBot.on_message(bot, attachment)
                self.assertIn("already have", attachment.reply.await_args.args[0])
                self.assertTrue(registry.cancel((55, 7)))
                await asyncio.wait_for(pending, 1)
                first.reply.assert_awaited_once_with("Cancelled your active request.", mention_author=False)
            collector.assert_awaited_once()
            bot.agent.respond.assert_not_awaited()
            self.assertFalse(registry.has_active((55, 7)))

        asyncio.run(scenario())

    def test_memory_is_queued_only_after_complete_reply_delivery(self) -> None:
        events: list[str] = []
        progress = SimpleNamespace(advance=AsyncMock(), claim=AsyncMock(return_value=None), discard=AsyncMock())

        async def deliver(*_args, **_kwargs):
            self.assertFalse(bot._active_requests.has_active((55, 7)))
            events.append("delivery")
            return DiscordReplyDelivery((), complete=True)

        bot = _pipeline_bot(InvocationReason.MENTION, agent=_test_agent())
        bot._message_context_collector.collect.return_value = AssembledContext(
            lines=["recent context"], message_ids=frozenset({31}), reply_report_symbols=("NVDA", "MU"),
        )
        bot._background_memory_writer.schedule.side_effect = lambda **_: events.append("memory")
        message = _pipeline_message(content="I follow NVDA.")
        reply = AgentReply("answer", None, StopReason.FINAL_TEXT, "success")

        with (
            patch.object(Agent, "respond", return_value=reply) as respond,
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

        self.assertEqual({31}, respond.await_args.args[0].scope().context_message_ids)
        self.assertEqual(("NVDA", "MU"), respond.await_args.args[0].scope().reply_report_symbols)
        self.assertEqual(["delivery", "memory"], events)
        bot._background_memory_writer.schedule.assert_called_once_with(
            guild_id=123, channel_id=55, user_id=7, source_message_id=44, current_message="I follow NVDA.",
            recent_context="recent context", correction_context=False, public_source=False,
        )
        bot._background_procedure_learner.schedule_from_reply.assert_called_once_with(
            guild_id=123, channel_id=55, user_id=7, source_message_id=44, request_text="I follow NVDA.",
            reply=reply,
        )

    def test_generation_error_retains_committed_receipt_and_diagnostics_without_learning(self) -> None:
        bot = _pipeline_bot(InvocationReason.MENTION, agent=_test_agent())
        message = _pipeline_message(jump_url="https://discord.com/channels/123/55/44")
        receipt = "Saved your watchlist: AMD."

        @asynccontextmanager
        async def transaction():
            yield SimpleNamespace(add=Mock(), flush=AsyncMock(), commit=AsyncMock())

        bot.database.session = transaction

        async def fail(request):
            request.scope().writes.latest = ToolExecutionResult(receipt, ToolStatus.OK, receipt=receipt)
            raise RuntimeError("provider unavailable")

        delivery = DiscordReplyDelivery((SimpleNamespace(id=77),), complete=True)
        with (
            _pipeline_patches(_breaker()),
            patch.object(Agent, "respond", side_effect=fail),
            patch("nycti.discord.message_pipeline.send_reply_diagnostics") as debug,
            patch("nycti.discord.message_pipeline.send_message_reply_chunks", return_value=delivery) as send,
            self.assertLogs("nycti.discord.message_pipeline", level="ERROR"),
        ):
            asyncio.run(NyctiBot.on_message(bot, message))
        self.assertEqual(1, sum("exc" in call.kwargs for call in debug.await_args_list))
        snapshot = bot.diagnostics.find(channel_id=55, reference_message_id=77, now=datetime.now(timezone.utc))
        self.assertEqual((snapshot.guild_id, snapshot.channel_id, snapshot.source_user_id, snapshot.source_message_id),
                         (123, 55, 7, 44))
        self.assertEqual(snapshot.context_lines, ("recent context",))
        self.assertEqual(send.await_args.args[2], snapshot.reply_text)
        self.assertIn(receipt, snapshot.reply_text)
        self.assertEqual(snapshot.metrics["agent_final_status"], "failed")
        self.assertEqual(snapshot.metrics["reply_chunks_delivered"], 1)
        bot._background_memory_writer.schedule.assert_not_called()
        bot._background_procedure_learner.schedule_from_reply.assert_not_called()

    def test_bad_bot_shortcut_requires_an_accepted_invocation(self) -> None:
        cases = (
            ("unaddressed does not bypass policy", None, "bad bot", False),
            ("accepted reply", InvocationReason.REPLY, "bad bot: stale answer", True),
        )
        for name, reason, content, handled in cases:
            with self.subTest(name):
                bot = _pipeline_bot(reason)
                message = _pipeline_message(content=content)
                with patch("nycti.discord.message_pipeline.handle_bad_bot_feedback", return_value=True) as feedback:
                    asyncio.run(NyctiBot.on_message(bot, message))
                if handled:
                    feedback.assert_awaited_once_with(bot, message)
                else:
                    feedback.assert_not_awaited()

    def test_plsfix_requires_an_explicit_exact_admin_id(self) -> None:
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
        class FakeChannel:
            def __init__(self) -> None:
                self.typing_calls = 0

            async def trigger_typing(self) -> None:
                self.typing_calls += 1

        async def run_test() -> int:
            channel = FakeChannel()
            done = asyncio.Event()
            with patch("nycti.discord.progress.TYPING_HEARTBEAT_SECONDS", 0.01):
                task = asyncio.create_task(_send_typing_while_pending(channel, done))
                await asyncio.sleep(0.025)
                done.set()
                await asyncio.wait_for(task, timeout=1)
            return channel.typing_calls

        self.assertGreaterEqual(asyncio.run(run_test()), 2)

    def test_typing_is_suppressed_during_discord_cooldown(self) -> None:
        channel = SimpleNamespace(trigger_typing=AsyncMock())
        with patch("nycti.discord.progress.DISCORD_OUTBOUND_CIRCUIT_BREAKER", _breaker(tripped=True)):
            asyncio.run(_try_send_typing_once(channel))

        channel.trigger_typing.assert_not_awaited()

    def test_command_tree_429_opens_cooldown_without_default_traceback(self) -> None:
        breaker = _breaker()
        interaction = SimpleNamespace(command=SimpleNamespace(name="reset"))
        wrapped_error = SimpleNamespace(original=_RateLimit())

        with patch("nycti.bot.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker):
            asyncio.run(NyctiCommandTree.on_error(SimpleNamespace(), interaction, wrapped_error))

        self.assertTrue(breaker.is_open)

    def test_progress_message_is_edited_into_final_reply(self) -> None:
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

    def test_plsfix_only_captures_explicit_diagnostic_commands(self) -> None:
        for text, expected in (("plsfix", True), (" PLSFIX: stale quotes", True), ("nycti pls fix this", False),
                               ("please fix", False), ("pls fix my title please", False), ("plsfix my title", False),
                               ("what does plsfix do?", False), ("please fix my profile", False)):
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
                message = _pipeline_message(
                    id=11, content="bad bot", jump_url="https://discord.com/channels/1/2/11",
                    channel=SimpleNamespace(id=2), guild=SimpleNamespace(id=1), author=SimpleNamespace(id=5, bot=False),
                    reference=SimpleNamespace(message_id=10), reply=AsyncMock(),
                )
                with (patch("nycti.feedback.send_bad_bot_feedback", new=AsyncMock(return_value=delivered)) as send,
                      patch("nycti.discord.message_pipeline.DiscordTurn") as turn):
                    asyncio.run(NyctiBot.on_message(bot, message))
                turn.assert_not_called()
                self.assertEqual(send_count, send.await_count)
                message.reply.assert_awaited_once_with(expected, mention_author=False)

    def test_send_error_debug_message_attaches_payload_file(self) -> None:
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
        block = format_latency_debug_block({
            "chat_model": "gpt-4.1-mini", "vision_model": "gpt-4.1-vision", "active_chat_model": "gpt-4.1-vision",
            "memory_model": "gpt-4.1-nano", "chat_prompt_tokens": 1200, "chat_completion_tokens": 300,
            "chat_total_tokens": 1500, "end_to_end_ms": 1000, "context_fetch_ms": 40, "ctx_recent_ms": 18,
            "channel_context_mode": "summary", "channel_context_multiplier": 2, "channel_context_status": "ok",
            "channel_context_fetch_count": 1, "channel_context_fetch_ms": 35, "channel_context_summary_tokens": 220,
            "memory_retrieval_ms": 30, "vision_summary_ms": 55, "native_tool_fallback_count": 1,
            "provider_recovery_notice": "native tool request was rejected; switched to plain/XML tool fallback",
            "tool_call_count": 3, "market_data_provider": "twelvedata", "stock_quote_symbols": "SPX, ES",
            "stock_quote_symbol_count": 2, "stock_quote_status": "mixed",
            "stock_quote_error": "Market quote for `SPX` failed because the Twelve Data request failed.",
            "stock_quote_count": 1, "stock_quote_ms": 45, "price_history_symbol": "SPY",
            "price_history_interval": "1day", "price_history_status": "ok", "price_history_error": "",
            "price_history_count": 1, "price_history_ms": 32, "web_search_query_count": 2, "web_search_ms": 120,
            "duplicate_tool_call_count": 1, "chat_empty_turn_count": 1, "chat_empty_turn_feature": "chat_reply",
            "chat_empty_final_count": 1, "chat_final_failure_count": 1, "chat_final_failure_reason": "empty",
            "chat_final_failure_error": "RuntimeError: provider unavailable",
            "chat_final_raw_output_kind": "tavily_dump", "chat_llm_ms": 800, "chat_usage_write_ms": 5,
            "chat_commit_ms": 10, "reply_generation_ms": 900, "agent_run_id": "run-123",
            "agent_model_turn_count": 2, "agent_tool_call_count": 3, "agent_stop_reason": "final_text",
        })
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
            ("datetime in another zone", format_current_datetime_context,
             datetime(2026, 7, 10, 20, 34, 56, tzinfo=timezone.utc), "America/Chicago", "Friday, July 10, 2026 at 3:34 PM CDT"),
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
