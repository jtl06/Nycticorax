from datetime import datetime, timezone
import json
from types import SimpleNamespace
from nycti.chat.tool_io import ToolStatus
from db_fakes import DatabaseCase
from tool_fakes import tool_outcome
import unittest
from unittest.mock import AsyncMock, patch

from nycti.bot import NyctiBot
from nycti.chat.evidence import EvidenceItem, EvidenceLedger
from nycti.chat.evidence_enforcement import _record_ledger_metrics
from nycti.discord.reply_controls import _dispatch, reply_view, snapshot_actions
from nycti.context_assembly import AssembledContext
from nycti.market_models import MarketReport, QuoteRow
from nycti.market_reports import MarketReceipt
from nycti.feedback import ResponseDiagnostics, ResponseDiagnosticSnapshot
from nycti.market_receipts import RECEIPTS_KEY
from nycti.request_control import ActiveRequestRegistry


def _quotes(price=101, display="image"):
    report = MarketReport((
        QuoteRow("AMD", price, "USD", -4.25, "overnight", "vs regular close"),
        QuoteRow("MU", 50, "USD", 1.5, "overnight", "vs regular close"),
    ), "overnight")
    return tool_outcome("id", "market_report", "{}", ToolStatus.OK, "internal packet",
                        receipt=MarketReceipt(report, display), latency_ms=1)


class PersistedRefreshTests(DatabaseCase):
    async def test_after_restart_only_the_new_chart_and_its_channel_recover_the_new_buttons(self):
        from nycti.discord.reply_controls import _share_refresh

        bot = SimpleNamespace(user=SimpleNamespace(id=9), diagnostics=ResponseDiagnostics(
            self.database, persist_snapshots=True,
        ))
        message = SimpleNamespace(channel=SimpleNamespace(), jump_url="https://example.org/11",
                                  reply=AsyncMock(return_value=SimpleNamespace(id=12)))
        interaction = SimpleNamespace(id=13, guild_id=1, channel_id=2, user=SimpleNamespace(id=3))
        await _share_refresh(bot, interaction, message, _quotes().result.receipt)
        diagnostics = ResponseDiagnostics(self.database, persist_snapshots=True)
        for channel, target in ((3, 12), (2, 11)):
            self.assertIsNone(await diagnostics.lookup(guild_id=1, channel_id=channel, reference_message_id=target))
        stored = await diagnostics.lookup(guild_id=1, channel_id=2, reference_message_id=12)
        refresh = json.loads(snapshot_actions(stored)["refresh"])
        self.assertEqual(["AMD", "MU"], refresh["symbols"])
        self.assertEqual("overnight", refresh["session"])
        self.assertEqual(3, stored.source_user_id)
        self.assertEqual((), stored.context_lines)


class ReplyControlsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.metrics = {}
        self.snapshot = ResponseDiagnosticSnapshot(
            datetime.now(timezone.utc), 1, 2, 3, "https://example.org", 4, "original", (), (), "answer", self.metrics,
        )
        cache = ResponseDiagnostics()
        cache.record(self.snapshot, bot_message_ids=[5])
        self.runner = AsyncMock(return_value=[_quotes()])
        self.bot = SimpleNamespace(
            database=None, settings=SimpleNamespace(persist_bad_bot_diagnostics=False, discord_guild_id=1),
            diagnostics=cache, _active_requests=ActiveRequestRegistry(), _reply_cooldowns={},
            agent=SimpleNamespace(tools=SimpleNamespace(run=self.runner),
                                  respond=AsyncMock(return_value=SimpleNamespace(text="Done."))),
            _render_discord_emojis=lambda answer, guild: answer,
            _message_context_collector=SimpleNamespace(collect=AsyncMock(return_value=AssembledContext(lines=["fresh"]))),
            user=SimpleNamespace(id=6),
        )
        self.interaction = SimpleNamespace(
            id=7, guild_id=1, guild=SimpleNamespace(id=1), channel_id=2,
            user=SimpleNamespace(id=4, display_name="A", global_name="A", bot=False),
            message=SimpleNamespace(id=5, author=self.bot.user, jump_url="https://example.org/5",
                                    reply=AsyncMock(return_value=SimpleNamespace(id=12)), channel=SimpleNamespace()),
            client=self.bot,
            channel=SimpleNamespace(fetch_message=AsyncMock(return_value=SimpleNamespace(
                author=SimpleNamespace(id=4), edited_at=None))),
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_market_buttons_use_original_receipt_and_only_share_refresh(self):
        self.interaction.user.id = 99
        receipt = {"requested_symbols": ["AMD", "MU"], "requested_session": "overnight", "view": "quotes"}
        self.metrics[RECEIPTS_KEY] = json.dumps([receipt])
        actions = list(snapshot_actions(self.snapshot))
        self.assertEqual(actions, ["refresh", "my_stocks", "performance", "drawdown", "relative"])
        self.assertEqual("1d", json.loads(snapshot_actions(self.snapshot)["relative"])["period"])
        view = reply_view(actions)
        for button, action in zip(view.children, actions):
            await button.callback(self.interaction)
            self.assertEqual(99, self.runner.await_args.kwargs["scope"].user_id)
            args = json.loads(self.runner.await_args.args[0][0].arguments)
            self.assertEqual("image", args["display"])
            self.assertEqual(args["symbols"], [] if action == "my_stocks" else ["AMD", "MU"])
            self.assertEqual(args["session"], "overnight" if action == "refresh" else "latest")
            self.assertEqual(args["view"], "quotes" if action in {"refresh", "my_stocks"} else action)
            if action == "refresh":
                self.interaction.followup.send.assert_not_awaited()
                sent = self.interaction.message.reply.await_args
                self.assertIsNone(sent.args[0])
                self.assertEqual(1, len(sent.kwargs["files"]))
                self.assertFalse(sent.kwargs["mention_author"])
                self.assertEqual(["Refresh", "My Stocks", "Performance", "Drawdown", "vs Market", "Why?"],
                                 [button.label for button in sent.kwargs["view"].children])
            else:
                self.interaction.response.defer.assert_awaited_with(ephemeral=True, thinking=True)
                private = self.interaction.followup.send.await_args
                self.assertTrue(private.kwargs["ephemeral"])
                self.assertEqual(1, len(private.kwargs["files"]))
                self.interaction.message.reply.assert_awaited_once()
        self.bot.agent.respond.assert_not_awaited()
        self.assertFalse(self.bot._active_requests.has_active((2, 4)))
        refresh = view.children[0]
        await refresh.callback(self.interaction)
        self.interaction.response.defer.assert_awaited_with(thinking=False)
        self.assertIn("few seconds", self.interaction.followup.send.await_args.args[0])
        self.assertTrue(self.interaction.followup.send.await_args.kwargs["ephemeral"])
        self.interaction.user.id = 4
        await refresh.callback(self.interaction)
        self.assertEqual(2, self.interaction.message.reply.await_count)
        for malformed in ([receipt, receipt], [{}], [{"requested_symbols": []}], "bad"):
            self.metrics[RECEIPTS_KEY] = json.dumps(malformed)
            self.assertFalse(snapshot_actions(self.snapshot))

    async def test_my_stocks_reads_only_the_clickers_saved_list_and_falls_back_privately(self):
        from nycti.chat.tool_runner import ToolRunner
        from nycti.db.models import UserSettings
        from nycti_benchmarks.fixtures import LiveBenchmarkFixtureExecutor
        from nycti_benchmarks.mock_discord import MockGuild

        self.metrics[RECEIPTS_KEY] = json.dumps([{"requested_symbols": ["AMD"], "requested_session": "regular"}])
        self.interaction.app_permissions = SimpleNamespace(attach_files=False)
        button = reply_view(["my_stocks"]).children[0]
        async with MockGuild() as guild:
            async with guild.db.session_factory.begin() as db:
                db.add(UserSettings(user_id=99, memory_enabled=True, market_watchlist=["NVDA"]))
                db.add(UserSettings(user_id=100, memory_enabled=False, market_watchlist=["MSFT"]))
            self.bot.agent.tools = ToolRunner(LiveBenchmarkFixtureExecutor(guild=guild))
            for member, expected in ((99, "NVDA: $210.25"), (100, "empty or disabled")):
                self.interaction.user.id = member
                await button.callback(self.interaction)
                private = self.interaction.followup.send.await_args
                self.assertTrue(private.kwargs["ephemeral"])
                self.assertIn(expected, private.args[0])
                self.assertNotRegex(private.args[0], "AMD|MSFT|since last check")
        self.bot.agent.respond.assert_not_awaited()
        self.interaction.message.reply.assert_not_awaited()

    async def test_refresh_failure_is_private_and_immediate_retry_is_public(self):
        self.metrics[RECEIPTS_KEY] = json.dumps([{"requested_symbols": ["AMD", "MU"], "requested_session": "overnight"}])
        refresh = reply_view(["refresh"]).children[0]
        self.runner.side_effect = [
            [tool_outcome("id", "market_report", "{}", ToolStatus.ERROR, "private", latency_ms=12)],
            [_quotes(display="text")],
        ]
        with self.assertLogs("nycti.discord.reply_controls", level="WARNING"):
            await refresh.callback(self.interaction)
        await refresh.callback(self.interaction)
        failure, = self.interaction.followup.send.await_args_list
        success = self.interaction.message.reply.await_args
        self.assertTrue(failure.kwargs["ephemeral"])
        self.assertNotIn("private", failure.args[0])
        self.assertIn("AMD: $101.00", success.args[0])
        self.assertNotIn("internal packet", success.args[0])

    async def test_failed_market_action_can_retry_without_exposing_internal_result(self):
        self.metrics[RECEIPTS_KEY] = json.dumps([{"requested_symbols": ["AMD", "MU"], "requested_session": "overnight"}])
        self.runner.side_effect = [
            [tool_outcome("id", "market_report", "{}", ToolStatus.ERROR, "private", latency_ms=12)],
            [_quotes(display="text")],
        ]
        with self.assertLogs("nycti.discord.reply_controls", level="WARNING"):
            error = await _dispatch(self.bot, self.interaction, "performance")
        self.assertIn("price history", error)
        self.assertNotIn("private", error)
        report = await _dispatch(self.bot, self.interaction, "performance")
        self.assertIn("AMD: $101.00", report.text)

    async def test_public_refresh_chain_uses_each_clicked_receipt_and_no_original_private_data(self):
        self.metrics[RECEIPTS_KEY] = json.dumps([{
            "requested_symbols": ["AMD", "MU"], "requested_session": "overnight", "view": "quotes",
            "display": "image", "rows": [
                {"symbol": "MU", "price": 49, "currency": "CAD", "session": "overnight"},
                {"symbol": "AMD", "price": 100, "currency": "USD", "session": "overnight"},
            ],
        }])
        self.snapshot.context_lines = ("private history",)
        self.interaction.user.id = 99
        await reply_view(["refresh"]).children[0].callback(self.interaction)
        next_snapshot = await self.bot.diagnostics.lookup(guild_id=1, channel_id=2, reference_message_id=12)
        self.assertIn("+1.00% since last check", next_snapshot.reply_text)
        self.assertNotIn("since last check", next_snapshot.reply_text.split("MU:")[1])
        self.assertEqual((), next_snapshot.context_lines)
        self.assertEqual("Refresh", next_snapshot.prompt)
        self.assertEqual(99, next_snapshot.source_user_id)
        self.assertEqual(7, next_snapshot.source_message_id)
        self.interaction.id = 18
        self.interaction.message.id = 12
        self.interaction.message.reply.return_value = SimpleNamespace(id=13)
        self.runner.return_value = [_quotes(price=111.1)]
        await self.interaction.message.reply.await_args.kwargs["view"].children[0].callback(self.interaction)
        latest = await self.bot.diagnostics.lookup(guild_id=1, channel_id=2, reference_message_id=13)
        self.assertIn("+10.00% since last check", latest.reply_text)
        self.assertNotIn("+11.10%", latest.reply_text)
        self.bot.agent.respond.assert_not_awaited()

    async def test_why_is_private_and_only_uses_displayed_movers_and_public_reads(self):
        self.interaction.user.id = 99
        rows = [
            {"symbol": symbol, "price": price, "percent": pct, "session": "regular", "source": "hidden"}
            for symbol, price, pct in [("AAA", 100, 1), ("BBB", 85, -15), ("CCC", 110, 10),
                                       ("DDD", None, -80), ("EEE", 1, 100)]
        ]
        self.metrics[RECEIPTS_KEY] = json.dumps([{
            "requested_symbols": ["AAA", "BBB", "CCC", "DDD"], "view": "quotes", "rows": rows,
        }])
        self.bot.agent.respond.return_value = SimpleNamespace(text="An unsupported explanation.", sources=())
        await reply_view(["why"]).children[0].callback(self.interaction)
        self.assertIn("couldn't verify", self.interaction.followup.send.await_args.args[0])
        self.assertTrue(self.interaction.followup.send.await_args.kwargs["ephemeral"])
        self.interaction.message.reply.assert_not_awaited()
        request = self.bot.agent.respond.await_args.args[0]
        self.assertFalse(request.include_memories)
        self.assertEqual({"quote", "web", "url_extract"}, request.tool_allowlist)
        self.assertIn("BBB -15.00%", request.context_lines[0])
        self.assertIn("CCC +10.00%", request.context_lines[0])
        for forbidden in ("AAA", "DDD", "EEE", "hidden", self.snapshot.prompt):
            self.assertNotIn(forbidden, request.prompt + request.context_lines[0])
        self.assertIn("few seconds", await _dispatch(self.bot, self.interaction, "why"))
        self.bot._reply_cooldowns.clear()
        self.bot.agent.respond.return_value = SimpleNamespace(text="Verified report.", sources=("https://example.org",))
        self.assertEqual("Verified report.", await _dispatch(self.bot, self.interaction, "why"))

    async def test_retry_preserves_live_corrections_but_will_not_replay_a_changed_message(self):
        self.metrics.update(agent_final_status="failed", _request_update_ids="10,11")
        messages = {
            n: SimpleNamespace(author=self.interaction.user, content=text, edited_at=None)
            for n, text in [(3, "original"), (10, "<@6> include overseas"), (11, "only this week")]
        }
        self.interaction.channel.fetch_message.side_effect = messages.__getitem__
        await _dispatch(self.bot, self.interaction, "retry")
        request = self.bot.agent.respond.await_args.args[0]
        self.assertEqual("original\nRequester update: include overseas\nRequester update: only this week", request.prompt)
        self.bot._reply_cooldowns.clear()
        messages[10].edited_at = datetime.now(timezone.utc)
        self.assertIn("changed", await _dispatch(self.bot, self.interaction, "retry"))
        self.bot.agent.respond.assert_awaited_once()

    async def test_expand_is_private_uses_only_public_answer_and_never_writes(self):
        self.interaction.user.id = 99
        self.snapshot.reply_text = "The build is faster because the compiler is reusing earlier work."
        self.snapshot.context_lines = ("hidden",)
        self.assertEqual(["expand"], list(snapshot_actions(self.snapshot)))
        await reply_view(["expand"]).children[0].callback(self.interaction)
        self.assertTrue(self.interaction.followup.send.await_args.kwargs["ephemeral"])
        request = self.bot.agent.respond.await_args.args[0]
        self.assertEqual(["Nycti: " + self.snapshot.reply_text], request.context_lines)
        self.assertNotIn(self.snapshot.prompt, request.prompt)
        self.assertFalse(request.include_memories)
        self.assertEqual(frozenset(), request.tool_allowlist)
        self.metrics["agent_successful_tool_sequence"] = "send_msg"
        self.assertNotIn("expand", snapshot_actions(self.snapshot))

    async def test_wrong_guild_channel_or_message_cannot_replay(self):
        self.metrics["agent_final_status"] = "failed"
        for obj, field in [(self.interaction, "channel_id"),
                           (self.interaction, "guild_id"), (self.interaction.message, "id")]:
            with self.subTest(field), patch.object(obj, field, 99):
                await _dispatch(self.bot, self.interaction, "retry")
                self.bot.agent.respond.assert_not_awaited()
                self.runner.assert_not_awaited()

    async def test_sources_only_from_web_evidence_and_summary_has_no_tools(self):
        self.interaction.user.id = 99
        self.snapshot.reply_text = "long " * 150
        self.metrics["agent_successful_tool_sequence"] = "quote, web"
        ledger = EvidenceLedger(items=(
            EvidenceItem("E-1", "web", "https://example.org/article", "excerpt", public=True),
            EvidenceItem("E-2", "memory_search", "https://private.invalid", "private"),
        ))
        _record_ledger_metrics(ledger, self.metrics)
        self.assertEqual(["sources", "research", "summary"], list(snapshot_actions(self.snapshot)))
        self.assertEqual("<https://example.org/article>", await _dispatch(self.bot, self.interaction, "sources"))
        self.bot.agent.respond.assert_not_awaited()
        await _dispatch(self.bot, self.interaction, "summary")
        self.assertEqual(frozenset(), self.bot.agent.respond.await_args.args[0].tool_allowlist)

    async def test_another_member_retries_with_own_access_and_account(self):
        self.interaction.user.id = 99
        self.metrics["agent_final_status"] = "failed"
        self.assertEqual("Done.", await _dispatch(self.bot, self.interaction, "retry"))
        self.bot._message_context_collector.collect.assert_awaited_once_with(
            self.interaction.channel.fetch_message.return_value, requester=self.interaction.user,
        )
        self.assertEqual(99, self.bot.agent.respond.await_args.args[0].user_id)

    async def test_another_member_researches_delivered_reply_not_private_prompt(self):
        self.interaction.user.id = 99
        self.metrics["agent_successful_tool_sequence"] = "web"
        self.assertEqual("Done.", await _dispatch(self.bot, self.interaction, "research"))
        args = self.bot.agent.respond.await_args.args[0]
        self.assertNotIn(self.snapshot.prompt, args.prompt)
        self.assertEqual(["Nycti: answer"], args.context_lines)

    async def test_read_only_follow_ups(self):
        for action, fields in [("retry", {"agent_final_status": "fallback"}),
                               ("research", {"agent_successful_tool_sequence": "web"})]:
            with self.subTest(action):
                self.metrics.clear()
                self.metrics.update(fields)
                self.bot._reply_cooldowns.clear()
                self.bot.agent.respond.reset_mock()
                await _dispatch(self.bot, self.interaction, action)
                kwargs = self.bot.agent.respond.await_args.args[0]
                self.assertIn("original", kwargs.prompt)
                if action == "retry":
                    self.assertEqual(["fresh"], kwargs.context_lines)
                self.assertIn("web", kwargs.tool_allowlist)
                self.assertFalse({"watchlist", "send_msg", "reminder", "report_issue"} & kwargs.tool_allowlist)
                self.assertEqual("deep" if action == "research" else None, kwargs.depth_override)

    async def test_reactions_bind_exact_message_and_ignore_bots(self):
        payload = SimpleNamespace(emoji=SimpleNamespace(id=None), guild_id=1, channel_id=2,
                                  message_id=5, user_id=4, member=SimpleNamespace(bot=False))
        class Thumb:
            id = None
            def __str__(self):
                return "\U0001f44e\U0001f3fd"
        payload.emoji = Thumb()
        with patch("nycti.bot.report_message", new_callable=AsyncMock) as report:
            await NyctiBot.on_raw_reaction_add(self.bot, payload)
            payload.member.bot = True
            await NyctiBot.on_raw_reaction_add(self.bot, payload)
            report.assert_awaited_once_with(self.bot, 1, 2, 5, 4, 5, "Thumbs-down reaction")
