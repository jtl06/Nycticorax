from datetime import datetime, timezone
import json
from types import SimpleNamespace

from nycti.chat.run_state import ToolStatus
from tool_fakes import tool_outcome
import unittest
from unittest.mock import AsyncMock, patch

from nycti.bot import NyctiBot
from nycti.chat.evidence import EvidenceItem, EvidenceLedger
from nycti.chat.evidence_enforcement import _record_ledger_metrics
from nycti.discord.reply_controls import _dispatch, reply_view, snapshot_actions
from nycti.feedback import ResponseDiagnosticCache, ResponseDiagnosticSnapshot
from nycti.market_receipts import RECEIPTS_KEY
from nycti.request_control import ActiveRequestRegistry


class ReplyControlsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.metrics = {}
        self.snapshot = ResponseDiagnosticSnapshot(
            datetime.now(timezone.utc), 1, 2, 3, "https://example.org", 4, "original", (), (), "answer", self.metrics,
        )
        cache = ResponseDiagnosticCache()
        cache.record(self.snapshot, bot_message_ids=[5])
        self.runner = AsyncMock(return_value=[tool_outcome("id", "market_report", "{}", ToolStatus.OK, "internal packet", direct_reply="Report", latency_ms=1)])
        self.bot = SimpleNamespace(
            database=None, settings=SimpleNamespace(persist_bad_bot_diagnostics=False, discord_guild_id=1),
            _response_diagnostic_cache=cache, _active_requests=ActiveRequestRegistry(), _reply_cooldowns={},
            agent=SimpleNamespace(tools=SimpleNamespace(run=self.runner),
                                  respond=AsyncMock(return_value=SimpleNamespace(text="Done."))),
            _render_discord_emojis=lambda answer, guild: answer,
            _message_context_collector=SimpleNamespace(build_message_context=AsyncMock(return_value=(["fresh"], [], []))),
            user=SimpleNamespace(id=6),
        )
        self.interaction = SimpleNamespace(
            id=7, guild_id=1, guild=SimpleNamespace(id=1), channel_id=2,
            user=SimpleNamespace(id=4, display_name="A", global_name="A", bot=False),
            message=SimpleNamespace(id=5, author=self.bot.user), client=self.bot,
            channel=SimpleNamespace(fetch_message=AsyncMock(return_value=SimpleNamespace(
                author=SimpleNamespace(id=4), edited_at=None))),
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_market_buttons_use_original_receipt_and_only_share_refresh(self):
        self.interaction.user.id = 99
        receipt = {"requested_symbols": ["AMD", "MU"], "requested_session": "overnight", "view": "quotes"}
        self.metrics[RECEIPTS_KEY] = json.dumps([receipt])
        actions = list(snapshot_actions(self.snapshot))
        self.assertEqual(actions, ["refresh", "performance", "drawdown"])
        view = reply_view(actions)
        for button, action in zip(view.children, actions):
            await button.callback(self.interaction)
            self.assertEqual(99, self.runner.await_args.kwargs["scope"].user_id)
            args = json.loads(self.runner.await_args.args[0][0].arguments)
            self.assertEqual(args["symbols"], ["AMD", "MU"])
            self.assertEqual(args["session"], "overnight" if action == "refresh" else "latest")
            self.assertEqual(args["view"], "quotes" if action == "refresh" else action)
            self.assertEqual(action != "refresh", self.interaction.followup.send.await_args.kwargs["ephemeral"])
            self.assertEqual(self.interaction.followup.send.await_args.args[0], "Report")
        self.bot.agent.respond.assert_not_awaited()
        self.assertFalse(self.bot._active_requests.has_active((2, 4)))
        refresh = view.children[0]
        await refresh.callback(self.interaction)
        self.interaction.response.defer.assert_awaited_with(thinking=False)
        self.assertIn("few seconds", self.interaction.followup.send.await_args.args[0])
        self.assertTrue(self.interaction.followup.send.await_args.kwargs["ephemeral"])
        self.interaction.user.id = 4
        await refresh.callback(self.interaction)
        self.assertEqual("Report", self.interaction.followup.send.await_args.args[0])
        self.assertFalse(self.interaction.followup.send.await_args.kwargs["ephemeral"])
        for malformed in ([receipt, receipt], [{}], [{"requested_symbols": []}], "bad"):
            self.metrics[RECEIPTS_KEY] = json.dumps(malformed)
            self.assertFalse(snapshot_actions(self.snapshot))

    async def test_refresh_failure_is_private_and_immediate_retry_is_public(self):
        self.metrics[RECEIPTS_KEY] = json.dumps([{"requested_symbols": ["AAA"]}])
        refresh = reply_view(["refresh"]).children[0]
        self.runner.side_effect = [
            [tool_outcome("id", "market_report", "{}", ToolStatus.ERROR, "private", latency_ms=12)],
            [tool_outcome("id", "market_report", "{}", ToolStatus.OK, "", direct_reply="Recovered", latency_ms=1)],
        ]
        with self.assertLogs("nycti.discord.reply_controls", level="WARNING"):
            await refresh.callback(self.interaction)
        await refresh.callback(self.interaction)
        failure, success = self.interaction.followup.send.await_args_list
        self.assertTrue(failure.kwargs["ephemeral"])
        self.assertNotIn("private", failure.args[0])
        self.assertFalse(success.kwargs["ephemeral"])
        self.assertEqual("Recovered", success.args[0])

    async def test_failed_market_action_can_retry_without_exposing_internal_result(self):
        self.metrics[RECEIPTS_KEY] = json.dumps([{"requested_symbols": ["AAA"]}])
        self.runner.side_effect = [
            [tool_outcome("id", "market_report", "{}", ToolStatus.ERROR, "private", latency_ms=12)],
            [tool_outcome("id", "market_report", "{}", ToolStatus.OK, "", direct_reply="Recovered", latency_ms=1)],
        ]
        with self.assertLogs("nycti.discord.reply_controls", level="WARNING"):
            error = await _dispatch(self.bot, self.interaction, "performance")
        self.assertIn("price history", error)
        self.assertNotIn("private", error)
        self.assertEqual("Recovered", await _dispatch(self.bot, self.interaction, "performance"))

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
            EvidenceItem("E-1", "web", "https://example.org/article", "excerpt"),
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
        self.bot._message_context_collector.build_message_context.assert_awaited_once_with(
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
