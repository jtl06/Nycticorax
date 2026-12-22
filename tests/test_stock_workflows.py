from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tool_fakes import ScriptedModel, chat_turn

from nycti.chat.orchestrator_support import looks_structurally_incomplete_answer, should_continue_answer
from nycti.chat.execution_plan import Conversation
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.tool_io import RequestScope, ToolStatus
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.tools.executor import ChatToolExecutor
from nycti.chat.tools.stock_workflows import parse_market_report, parse_watchlist
from nycti.config import Settings
from nycti.db.models import Memory, UserSettings
from nycti.db.session import Database, WATCHLIST_SCHEMA_MIGRATION
from nycti.market_data import build_market_report, fetch_quote_inputs, select_quote_row
from nycti.market_reports import render_market_report, render_quote
from nycti.llm.types import LLMChatTurn, LLMUsage
from nycti.llm.tool_calls import LLMToolCall
from nycti.memory.service import MemoryService
from nycti.twelvedata.models import TwelveDataQuote
from nycti.yahoo.models import YahooMarketSnapshot
from nycti.yahoo.client import _parse_quote_page_market_snapshot

NOW = datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc)
SYMBOLS = tuple("NVDA AAPL META GOOG SNDK MU AMD INTC MSFT VT VOO SPCX SKHY WDC STX AVGO ARM".split())


def quote(symbol="NVDA", **overrides):
    values = dict(symbol=symbol, name=symbol, exchange="NASDAQ", instrument_type="Common Stock",
                  currency="USD", datetime="2026-10-05", close=101.0, previous_close=100.0,
                  change=1.0, percent_change=1.0, is_market_open=True)
    return TwelveDataQuote(**(values | overrides))


class Quotes:
    api_key = "fixture"

    def __init__(self):
        self.calls = []
        self.active = self.peak = 0

    async def get_market_quote(self, symbol):
        self.calls.append(symbol)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0)
            if symbol == "FAIL":
                raise ValueError("synthetic provider failure")
            return quote(symbol)
        finally:
            self.active -= 1


class StockWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_turn_actual_receipts_keep_scope_through_session_and_subset_changes(self):
        from nycti.feedback import ResponseDiagnostics, ResponseDiagnosticSnapshot
        from nycti.market_receipts import RECEIPTS_KEY, visible_report_context

        now = datetime.now(timezone.utc)
        unavailable = {"FAIL"}
        snapshots = []

        async def snapshot(symbol):
            snapshots.append(symbol)
            if symbol in unavailable:
                raise ValueError("offline fixture")
            return YahooMarketSnapshot(symbol=symbol, currency="USD", regular_price=100,
                regular_previous_close=90, regular_timestamp=int(now.timestamp()) - 3600,
                extended_price=102, extended_timestamp=int(now.timestamp()) - 1, extended_session="overnight")
        self.executor.yahoo_finance_client = SimpleNamespace(get_market_snapshot=snapshot)
        await self.call("watchlist", {"action": "replace", "symbols": ["GOOG", "MSFT"]})
        cache = ResponseDiagnostics()
        bot = SimpleNamespace(user=SimpleNamespace(id=777), diagnostics=cache)
        conversation, delivered = [], []
        prior_answer = ""

        for index, (prompt, scope, session) in enumerate((
            ("Quote NVDA, AMD and FAIL.", ["NVDA", "AMD", "FAIL"], "regular"),
            ("overnight then", None, "overnight"),
            ("just AMD this time", ["AMD"], "latest"),
            ("refresh those", None, "latest"),
        )):
            receipts = await visible_report_context(bot, list(reversed(delivered)), now=now)
            expected = scope or json.loads(receipts[1].split("] ", 1)[1])[-1]["requested_symbols"]
            messages = [*conversation, {"role": "user", "content": "\n".join(receipts)},
                        {"role": "user", "content": prompt}]

            async def decide(**kwargs):
                self.assertEqual(messages, kwargs["messages"][:len(messages)])
                if prior_answer:
                    self.assertTrue(any(item.get("content") == prior_answer for item in kwargs["messages"]))
                    self.assertIn('"requested_symbols"', "\n".join(str(item.get("content")) for item in kwargs["messages"]))
                return LLMChatTurn(text="", raw_text="", reasoning_content="", finish_reason="tool_calls",
                    usage=LLMUsage("chat_reply", "fixture", 10, 10, 20, 0),
                    tool_calls=[LLMToolCall(id=f"turn{index}", name="market_report", arguments=json.dumps(
                        {"symbols": expected, "session": session, "finish": True}))])

            llm = SimpleNamespace(complete_chat_turn=AsyncMock(side_effect=decide))
            orchestrator = ChatOrchestrator(settings=self.settings, llm_client=llm, tool_runner=ToolRunner(self.executor))
            snapshots.clear()
            before = len(self.quotes.calls)
            metrics = {}
            reply, _ = await orchestrator.run(
                Conversation(
                    chat_model="fixture", messages=messages,
                    scope=RequestScope(user_id=1, guild_id=9, channel_id=10, source_message_id=100 + index),
                    request_text=prompt,
                ), metrics=metrics,
            )
            answer = reply.text
            self.assertEqual(sorted(expected), snapshots)
            # The instant overnight snapshot needs no second feed; failed reads still do.
            required = expected if session == "regular" else unavailable.intersection(expected)
            self.assertEqual(sorted(required), self.quotes.calls[before:])
            self.assertEqual(1, llm.complete_chat_turn.await_count)
            self.assertEqual(1, metrics["server_rendered_reply_count"])
            self.assertNotIn("GOOG", answer)
            self.assertNotIn("MSFT", answer)
            if index < 2:
                self.assertIn("FAIL: unavailable", answer)
            if index == 1:
                self.assertIn("overnight", answer)
                self.assertNotIn("AH", answer)
            if index >= 2:
                self.assertNotIn("NVDA", answer)
            receipt = json.loads(str(metrics[RECEIPTS_KEY]))[-1]
            self.assertEqual(sorted(expected), receipt["requested_symbols"])
            cache.record(ResponseDiagnosticSnapshot(captured_at=now, guild_id=9, channel_id=10,
                source_message_id=100 + index, source_message_url="", source_user_id=1, prompt=prompt,
                context_lines=(), image_context_lines=(), reply_text=answer, metrics=metrics),
                bot_message_ids=[200 + index])
            delivered.append(SimpleNamespace(id=200 + index, author=SimpleNamespace(id=777),
                guild=SimpleNamespace(id=9), channel=SimpleNamespace(id=10)))
            conversation.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": answer}])
            prior_answer = answer
            # A changed saved default must not replace the basket in a visible report receipt.
            await self.call("watchlist", {"action": "replace", "symbols": ["SPY"]})

    async def test_analysis_views_use_history_recovery_and_typed_receipts(self):
        from nycti.twelvedata.models import TwelveDataTimeSeries, TwelveDataTimeSeriesPoint
        from nycti.twelvedata.models import TwelveDataRateLimitError
        from nycti.market_analysis import period_start
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        today = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York")).date()
        start = period_start(today, "1mo")
        async def history(symbol, **kwargs):
            if symbol == "FAIL":
                raise OSError("fixture failure")
            return TwelveDataTimeSeries(symbol, None, None, None, "USD", "1day", [
                TwelveDataTimeSeriesPoint(today.isoformat(), close=90, high=95),
                TwelveDataTimeSeriesPoint((start + timedelta(days=2)).isoformat(), close=110, high=120),
                TwelveDataTimeSeriesPoint(start.isoformat(), close=100, high=105),
            ], provider="Yahoo Finance")
        self.quotes.get_price_history = AsyncMock(side_effect=TwelveDataRateLimitError("credits exhausted"))
        alternate = AsyncMock(side_effect=history)
        self.executor.yahoo_finance_client = SimpleNamespace(get_price_history=alternate)
        for view, percent in (("performance", -10), ("drawdown", -25)):
            result = await self.call("market_report", {"symbols": ["AAA", "FAIL"], "view": view,
                                                     "period": "1mo", "finish": True})
            self.assertTrue(result.terminal)
            self.assertEqual(1, result.metrics["market_report_success_count"])
            self.assertEqual(view, result.receipt.report.view)
            self.assertEqual("image", result.receipt.display)
            self.assertAlmostEqual(percent, result.receipt.report.rows[0].percent)
            self.assertIsNone(result.receipt.report.rows[1].percent)
            self.assertIn("FAIL: unavailable", result.direct_reply)
            self.assertNotIn("all-time", result.direct_reply)
        self.assertEqual(4, alternate.await_count)
        self.assertEqual(4, self.quotes.get_price_history.await_count)

    async def test_ytd_watchlist_delivers_one_chart_and_keeps_period_for_refresh(self):
        from nycti.discord.reply_controls import reply_actions
        from nycti.discord.reply_delivery import _render_reply
        from nycti.twelvedata.models import TwelveDataTimeSeries, TwelveDataTimeSeriesPoint as Bar

        await self.call("watchlist", {"action": "replace", "symbols": ["NEW", "AAA"]})

        async def history(symbol, **options):
            bars = [Bar("2026-10-05", close=122)]
            if symbol == "AAA":
                bars.append(Bar("2025-12-31", close=100))
            return TwelveDataTimeSeries(symbol, None, None, None, "USD", "1day", bars)

        self.quotes.get_price_history = history
        args = {"symbols": [], "view": "performance", "period": "ytd", "finish": True}
        scope = RequestScope(user_id=1, guild_id=9, channel_id=10, as_of=NOW)
        model = ScriptedModel(chat_turn("", LLMToolCall("ytd", "market_report", json.dumps(args))))
        chat = ChatOrchestrator(settings=self.settings, llm_client=model, tool_runner=ToolRunner(self.executor))
        reply, _ = await chat.run(Conversation(chat_model="fixture", messages=[], scope=scope,
                                               request_text="YTD gains for watchlist"))
        self.assertEqual(1, len(model.calls))
        report, = reply.reports
        self.assertEqual(("AAA", "NEW"), report.symbols)
        self.assertEqual("image", report.display)
        self.assertFalse(self.quotes.calls)
        body, images = await _render_reply(reply.answer, reply.receipts, can_attach=True)
        self.assertEqual("", body)
        self.assertEqual(1, len(images))
        self.assertTrue(images[0].filename.startswith("nycti-watchlist-"))
        actions = reply_actions(reply)
        for name in ("refresh", "performance", "drawdown"):
            payload = json.loads(actions[name])
            self.assertEqual(("image", "ytd", ["AAA", "NEW"]),
                             (payload["display"], payload["period"], payload["symbols"]))
        self.assertEqual("performance", json.loads(actions["refresh"])["view"])
        text, files = await _render_reply(reply.answer, reply.receipts, can_attach=False)
        self.assertFalse(files)
        self.assertIn("AAA: +22.00%", text)
        self.assertIn("NEW: unavailable", text)
        self.assertNotIn("split-adjusted", text)
        explicit = await self.executor.execute(
            tool_name="market_report", arguments=json.dumps(dict(args, display="text")), scope=scope)
        self.assertIn("split-adjusted", explicit.content)
        self.assertEqual((text, []), await _render_reply("", (explicit.receipt,), can_attach=True))

    async def test_real_report_receipt_roundtrip_scopes_public_context_and_fetches_again(self):
        from datetime import timedelta
        from nycti.feedback import ResponseDiagnostics
        from nycti.feedback_store import ResponseDiagnosticSnapshot, persist_response_diagnostic_snapshot
        from nycti.market_receipts import RECEIPTS_KEY, serialize_receipts, visible_report_context

        result = await self.call("market_report", {"symbols": ["NVDA", "AMD"], "session": "latest", "finish": True})
        self.assertTrue(result.terminal)
        self.assertIn("NVDA", result.direct_reply)
        metrics = {RECEIPTS_KEY: serialize_receipts((result.receipt,))}
        now = datetime.now(timezone.utc)
        snapshot = ResponseDiagnosticSnapshot(
            captured_at=now, guild_id=9, channel_id=10, source_message_id=100,
            source_message_url="", source_user_id=1, prompt="private original prompt",
            context_lines=("private memory",), image_context_lines=(), reply_text=result.direct_reply,
            metrics=metrics,
        )
        cache = ResponseDiagnostics()
        cache.record(snapshot, bot_message_ids=[200, 201])
        self.assertTrue(await persist_response_diagnostic_snapshot(self.database, snapshot=snapshot, enabled=True))
        # A restart removes RAM diagnostics; only the public receipt should be read back from SQL.
        bot = SimpleNamespace(user=SimpleNamespace(id=777), diagnostics=ResponseDiagnostics(self.database, persist_snapshots=True))
        message = SimpleNamespace(id=200, author=SimpleNamespace(id=777), guild=SimpleNamespace(id=9),
                                  channel=SimpleNamespace(id=10))
        lines = await visible_report_context(bot, [message], now=now)
        self.assertEqual(len(lines), 2)
        public, = json.loads(lines[1].split("] ", 1)[1])
        self.assertEqual(public["requested_symbols"], ["AMD", "NVDA"])
        group, = public["groups"]
        rows = [dict(zip(group["columns"], values, strict=True)) for values in group["rows"]]
        self.assertEqual(rows[0]["reference_price"], 100.0)
        self.assertEqual(rows, json.loads(metrics[RECEIPTS_KEY])[0]["rows"])
        self.assertNotIn("private", " ".join(lines))
        for field in ("guild", "channel", "author"):
            original = getattr(message, field)
            setattr(message, field, SimpleNamespace(id=888))
            self.assertEqual(await visible_report_context(bot, [message], now=now), [])
            setattr(message, field, original)
        self.assertEqual(await visible_report_context(bot, [message], now=now + timedelta(days=30)), [])
        before = len(self.quotes.calls)
        symbols = json.loads(str(metrics[RECEIPTS_KEY]))[0]["requested_symbols"]
        await self.call("market_report", {"symbols": symbols, "session": "latest", "finish": True}, user_id=2)
        self.assertEqual(self.quotes.calls[before:], ["AMD", "NVDA"])

    async def test_real_report_keeps_unavailable_rows_and_separate_receipts(self):
        from nycti.market_receipts import serialize_receipts
        reports = []
        for symbols in (["NVDA", "FAIL"], ["MU"]):
            result = await self.call("market_report", {"symbols": symbols, "finish": True})
            reports.append(result.receipt)
        receipts = json.loads(serialize_receipts(tuple(reports)))
        self.assertEqual(receipts[0]["requested_symbols"], ["FAIL", "NVDA"])
        self.assertIsNone(receipts[0]["rows"][0]["price"])
        self.assertEqual(receipts[1]["requested_symbols"], ["MU"])

    async def test_all_failed_terminal_report_returns_for_recovery(self):
        result = await self.call("market_report", {"symbols": ["FAIL"], "session": "overnight", "finish": True})
        self.assertEqual(ToolStatus.ERROR, result.status)
        self.assertFalse(result.terminal)
        self.assertFalse(result.direct_reply)
        self.assertIn("session=latest", result.content)
        self.assertIn("casual AH/after-hours", result.content)
        self.assertIn("explicit session-only", result.content)

    async def test_session_failure_then_latest_recovers_same_explicit_basket(self):
        now = datetime.now(timezone.utc)
        self.executor.yahoo_finance_client = SimpleNamespace(get_market_snapshot=AsyncMock(
            return_value=YahooMarketSnapshot(symbol="NVDA", currency="USD", regular_price=200,
                regular_timestamp=int(now.timestamp()) - 3600, extended_session="pre",
                extended_price=202, extended_timestamp=int(now.timestamp()) - 10)))
        turns = [LLMChatTurn(text="", raw_text="", reasoning_content="", finish_reason="tool_calls",
            usage=LLMUsage("chat_reply", "fixture", 10, 10, 20, 0),
            tool_calls=[LLMToolCall(id=mode, name="market_report", arguments=json.dumps(
                {"symbols": ["NVDA"], "session": mode, "finish": True}))])
            for mode in ("overnight", "latest")]
        llm = SimpleNamespace(complete_chat_turn=AsyncMock(side_effect=turns))
        orchestrator = ChatOrchestrator(settings=self.settings, llm_client=llm, tool_runner=ToolRunner(self.executor))
        reply, _ = await orchestrator.run(
            Conversation(
                chat_model="fixture", messages=[{"role": "user", "content": "Update those again"}],
                scope=RequestScope(user_id=2, guild_id=9, channel_id=10, source_message_id=100),
                request_text="Update those again",
            ), metrics={},
        )
        answer = reply.text
        self.assertEqual(2, llm.complete_chat_turn.await_count)
        self.assertIn("NVDA", answer)
        self.assertIn("premarket", answer)
        self.assertNotIn("unavailable", answer)
        self.assertEqual(["NVDA", "NVDA"], self.quotes.calls)

    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.settings = Settings(discord_token="test", openai_api_key="test",
                                 database_url=f"sqlite+aiosqlite:///{Path(self.temp.name) / 'test.db'}")
        self.database = Database(self.settings)
        await self.database.init_models()
        async with self.database.session() as session:
            session.add_all([UserSettings(user_id=1, memory_enabled=True),
                             UserSettings(user_id=2, memory_enabled=True),
                             UserSettings(user_id=3, memory_enabled=False)])
            await session.commit()
        self.quotes = Quotes()
        self.memory = MemoryService(None, None, llm_client=None, embedding_model=None)
        self.executor = ChatToolExecutor(
            database=self.database, settings=self.settings, llm_client=None,
            market_data_client=self.quotes, tavily_client=None, memory_service=self.memory,
            channel_alias_service=None, reminder_service=None, bot=None,
        )

    async def asyncTearDown(self):
        await self.database.engine.dispose()
        self.temp.cleanup()

    async def call(self, tool, payload, *, user_id=1):
        return await self.executor.execute(tool_name=tool, arguments=json.dumps(payload),
                                           scope=RequestScope(guild_id=9, channel_id=10, source_message_id=100, user_id=user_id))

    async def test_update_then_market_update_quotes_all_17_and_persists_after_restart(self):
        saved = await self.call("watchlist", {"action": "replace", "symbols": [*SYMBOLS, "AMD"]})
        self.assertEqual(ToolStatus.OK, saved.status)
        await self.database.engine.dispose()
        report = await self.call("market_report", {"symbols": [], "session": "regular"})
        self.assertEqual(set(SYMBOLS), set(self.quotes.calls))
        self.assertEqual(17, report.metrics["market_report_success_count"])
        self.assertEqual(17, len([line for line in report.content.splitlines() if line.startswith("- ")]))
        self.assertIn("2026-10-05", report.content)
        self.assertNotIn("2026-10-05", report.direct_reply)
        self.assertNotIn("provider timestamps", report.direct_reply)
        self.assertLessEqual(self.quotes.peak, 10)
        self.assertGreater(self.quotes.peak, 1)

    async def test_explicit_subset_does_not_expand_and_list_only_does_not_fetch(self):
        await self.call("watchlist", {"action": "replace", "symbols": list(SYMBOLS)})
        listed = await self.call("watchlist", {"action": "get"})
        self.assertEqual(17, listed.metrics["watchlist_symbol_count"])
        self.assertEqual([], self.quotes.calls)
        await self.call("market_report", {"symbols": ["NVDA", "AMD"]})
        self.assertEqual(["AMD", "NVDA"], self.quotes.calls)

    async def test_members_see_the_same_ticker_order_without_sharing_or_rewriting_baskets(self):
        from nycti.market_receipts import serialize_receipts

        baskets = {1: ["NVDA", "GOOG", "AMD", "MU"], 2: ["MU", "AMD", "SPY", "NVDA"]}
        for user_id, basket in baskets.items():
            await self.call("watchlist", {"action": "replace", "symbols": basket}, user_id=user_id)
        for user_id, basket in baskets.items():
            ordered = sorted(basket)
            listed = await self.call("watchlist", {"action": "get"}, user_id=user_id)
            self.assertEqual(listed.direct_reply, "Your watchlist: " + ", ".join(ordered) + ".")
            chart = await self.call("market_report", {"finish": True}, user_id=user_id)
            self.assertEqual([row.symbol for row in chart.receipt.report.rows], ordered)
            saved, = json.loads(serialize_receipts((chart.receipt,)))
            self.assertEqual(saved["requested_symbols"], ordered)
            # A different member refreshes a report issued before canonical ordering.
            refresh = await self.call("market_report", {"symbols": basket, "display": "text"}, user_id=3 - user_id)
            self.assertEqual(list(refresh.receipt.symbols), ordered)
            self.assertEqual([line.split(":")[0].split()[-1] for line in refresh.direct_reply.splitlines()[1:]], ordered)
        async with self.database.session() as session:
            stored = await session.execute(select(UserSettings.user_id, UserSettings.market_watchlist)
                                           .where(UserSettings.user_id.in_(baskets)))
            self.assertEqual(dict(stored.all()), baskets)

    async def test_add_remove_clear_and_user_isolation(self):
        await self.call("watchlist", {"action": "replace", "symbols": ["NVDA", "MU"]})
        await self.call("watchlist", {"action": "add", "symbols": ["AMD", "NVDA"]})
        result = await self.call("watchlist", {"action": "remove", "symbols": ["MU"]})
        self.assertEqual("Saved your watchlist: AMD, NVDA.", result.content)
        other = await self.call("watchlist", {"action": "get"}, user_id=2)
        self.assertNotIn("NVDA", other.content)
        await self.call("watchlist", {"action": "replace", "symbols": []})
        report = await self.call("market_report", {})
        self.assertEqual(ToolStatus.EMPTY, report.status)
        self.assertEqual([], self.quotes.calls)

    async def test_first_personal_edit_does_not_adopt_shared_suggestions(self):
        async with self.database.session() as session:
            session.add_all([
                Memory(user_id=1, guild_id=9, visibility="private", category="preference",
                       predicate="stock_ticker_interest_amd", object_text="AMD", summary="Tracks AMD", confidence=0.9),
                Memory(user_id=2, guild_id=9, visibility="guild_shared", category="preference",
                       predicate="shared_market_report_ticker_mu", object_text="MU", summary="Include MU", confidence=0.9),
            ])
            await session.commit()
        for action, symbol, expected in (("add", "INTC", ["AMD", "INTC"]), ("remove", "AMD", [])):
            with self.subTest(action=action):
                before = await self.call("watchlist", {"action": "get"})
                self.assertEqual(before.direct_reply, "Your watchlist: AMD, MU.")
                edited = await self.call("watchlist", {"action": action, "symbols": [symbol]})
                self.assertEqual(edited.status, ToolStatus.OK)
                async with self.database.session() as session:
                    owner = await session.scalar(select(UserSettings).where(UserSettings.user_id == 1))
                    self.assertEqual(owner.market_watchlist, expected)
                reset = await self.call("watchlist", {"action": "reset"})
                self.assertIn("AMD, MU", reset.direct_reply)

    async def test_disabled_memory_cannot_write_or_claim_saved(self):
        result = await self.call("watchlist", {"action": "replace", "symbols": ["NVDA"]}, user_id=3)
        self.assertEqual(ToolStatus.ERROR, result.status)
        self.assertFalse(result.direct_reply)

    async def test_copy_report_merges_once_for_caller_and_never_saves_a_partial_list(self):
        async def copy(*symbols, user_id=1):
            scope = RequestScope(guild_id=9, channel_id=10, user_id=user_id, reply_report_symbols=symbols)
            return await self.executor.execute(tool_name="watchlist", scope=scope,
                                               arguments='{"action":"add_report","finish":true}')

        await self.call("watchlist", {"action": "replace", "symbols": ["MU", "INTC"]})
        await self.call("watchlist", {"action": "replace", "symbols": ["AMD", "MU", "MSFT"]}, user_id=2)
        self.assertEqual(ToolStatus.EMPTY, (await copy()).status)
        self.assertIn("disabled", (await copy("AMD", user_id=3)).direct_reply)
        for _ in range(2):
            result = await copy("AMD", "MU")
            self.assertEqual(ToolStatus.OK, result.status)
            self.assertEqual("Saved your watchlist: AMD, INTC, MU.", result.direct_reply)
        self.assertIn("at most 40", (await copy(*(f"T{i}" for i in range(38)))).direct_reply)
        self.assertEqual(ToolStatus.EMPTY, (await copy("NVDA", "bad symbol")).status)
        self.assertEqual("Your watchlist: AMD, INTC, MU.", (await self.call("watchlist", {"action": "get"})).direct_reply)
        owner = await self.call("watchlist", {"action": "get"}, user_id=2)
        self.assertEqual("Your watchlist: AMD, MSFT, MU.", owner.direct_reply)
        self.assertFalse(self.quotes.calls)

    async def test_failed_commit_does_not_return_success_and_rolls_back(self):
        with patch("sqlalchemy.ext.asyncio.AsyncSession.commit", side_effect=RuntimeError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                await self.call("watchlist", {"action": "replace", "symbols": ["NVDA"]})
        async with self.database.session() as session:
            value = await session.scalar(select(UserSettings.market_watchlist).where(UserSettings.user_id == 1))
        self.assertIsNone(value)

    async def test_same_batch_report_observes_write_even_when_emitted_first(self):
        calls = [SimpleNamespace(id="report", name="market_report", arguments="{}"),
                 SimpleNamespace(id="save", name="watchlist", arguments=json.dumps({"action": "replace", "symbols": list(SYMBOLS)}))]
        outcomes = await ToolRunner(self.executor).run(
            calls, scope=RequestScope(user_id=1, guild_id=9, channel_id=10, source_message_id=100),
        )
        self.assertEqual(17, outcomes[0].result.metrics["market_report_success_count"])
        self.assertTrue(all(outcome.result.direct_reply for outcome in outcomes))

    async def test_concurrent_adds_do_not_lose_symbols(self):
        await asyncio.gather(*(self.call("watchlist", {"action": "add", "symbols": [symbol]})
                               for symbol in ("NVDA", "AMD", "MU")))
        result = await self.call("watchlist", {"action": "get"})
        self.assertEqual(3, result.metrics["watchlist_symbol_count"])

    async def test_conversation_update_then_quote_uses_one_model_turn_each(self):
        for prompt, tool, payload in (
            ("Replace my watchlist with " + ", ".join(SYMBOLS), "watchlist", {"action": "replace", "symbols": list(SYMBOLS)}),
            ("market update", "market_report", {"symbols": [], "session": "latest"}),
        ):
            turn = LLMChatTurn(text="", raw_text="", reasoning_content="", finish_reason="tool_calls",
                              usage=LLMUsage("chat_reply", "fixture", 10, 10, 20, 0),
                              tool_calls=[LLMToolCall(id="call1", name=tool, arguments=json.dumps(payload | {"finish": True}))])
            llm = SimpleNamespace(complete_chat_turn=AsyncMock(return_value=turn))
            orchestrator = ChatOrchestrator(settings=self.settings, llm_client=llm, tool_runner=ToolRunner(self.executor))
            metrics = {}
            reply, _ = await orchestrator.run(
                Conversation(
                    chat_model="fixture", messages=[{"role": "user", "content": prompt}],
                    scope=RequestScope(user_id=1, guild_id=9, channel_id=10, source_message_id=100),
                    request_text=prompt,
                ), metrics=metrics,
            )
            answer = reply.text
            self.assertEqual(1, llm.complete_chat_turn.await_count)
            self.assertEqual(1, metrics["server_rendered_reply_count"])
            for symbol in SYMBOLS:
                self.assertIn(symbol, answer)

    async def test_cancel_during_commit_settles_only_the_inflight_watchlist_edit(self):
        started, release = asyncio.Event(), asyncio.Event()
        commit = AsyncSession.commit

        async def delayed_commit(session):
            started.set()
            await release.wait()
            await commit(session)

        scope = RequestScope(user_id=1, guild_id=9, channel_id=10)
        with patch.object(AsyncSession, "commit", delayed_commit):
            task = asyncio.create_task(ToolRunner(self.executor).run([
                LLMToolCall("first", "watchlist", '{"action":"replace","symbols":["AMD"]}'),
                LLMToolCall("second", "watchlist", '{"action":"add","symbols":["MU"]}'),
                LLMToolCall("report", "market_report", "{}"),
            ], scope=scope))
            await asyncio.wait_for(started.wait(), timeout=1)
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(scope.writes.interrupted("Stopped."), "Stopped.\nSaved your watchlist: AMD.")
        self.assertEqual((await self.call("watchlist", {"action": "get"})).content, "Your watchlist: AMD.")
        self.assertEqual(self.quotes.calls, [])

    async def test_unverified_commit_stops_edits_and_reports_without_guessing_or_retrying(self):
        turn = LLMChatTurn(text="", raw_text="", reasoning_content="", finish_reason="tool_calls",
            usage=LLMUsage("chat_reply", "fixture", 1, 1, 2, 0), tool_calls=[
                LLMToolCall("report", "market_report", '{"symbols":[],"finish":true}'),
                LLMToolCall("first", "watchlist", '{"action":"replace","symbols":["AMD"]}'),
                LLMToolCall("second", "watchlist", '{"action":"add","symbols":["MU"]}'),
            ])
        llm = SimpleNamespace(complete_chat_turn=AsyncMock(return_value=turn))
        chat = ChatOrchestrator(settings=self.settings, llm_client=llm, tool_runner=ToolRunner(self.executor))
        with patch.object(AsyncSession, "commit", side_effect=RuntimeError("private database error")) as commit:
            reply, _ = await chat.run(Conversation(
                chat_model="fixture", messages=[], scope=RequestScope(user_id=1, guild_id=9, channel_id=10),
                request_text="Change my watchlist and quote it.",
            ))
        self.assertIn("couldn't verify", reply.text)
        self.assertNotIn("Saved", reply.text)
        self.assertNotIn("private database error", reply.text)
        self.assertEqual(reply.status, "failed")
        self.assertFalse(reply.reports or self.quotes.calls)
        commit.assert_awaited_once()
        llm.complete_chat_turn.assert_awaited_once()

    async def test_failed_edit_blocks_same_batch_report_of_old_list(self):
        calls = [SimpleNamespace(id="save", name="watchlist", arguments='{"action":"add","symbols":["NVDA"]}'),
                 SimpleNamespace(id="report", name="market_report", arguments="{}")]
        outcomes = await ToolRunner(self.executor).run(
            calls, scope=RequestScope(user_id=3, guild_id=9, channel_id=10, source_message_id=100),
        )
        self.assertTrue(all(outcome.result.status == ToolStatus.ERROR for outcome in outcomes))
        self.assertEqual([], self.quotes.calls)

    async def test_report_delivery_is_independent_of_diagnostics_and_matches_saved_buttons(self):
        from nycti.discord.reply_controls import reply_actions, snapshot_actions
        from nycti.market_report_images import render_receipt_images
        from nycti.market_receipts import RECEIPTS_KEY, serialize_receipts

        turn = LLMChatTurn(
            text="", raw_text="", reasoning_content="", finish_reason="tool_calls",
            usage=LLMUsage("chat_reply", "fixture", 1, 1, 2, 0),
            tool_calls=[LLMToolCall("report", "market_report", '{"symbols":["AAA","BBB"],"finish":true}')],
        )
        chat = ChatOrchestrator(
            settings=self.settings, llm_client=SimpleNamespace(complete_chat_turn=AsyncMock(return_value=turn)),
            tool_runner=ToolRunner(self.executor),
        )
        reply, _ = await chat.run(Conversation(
            chat_model="fixture", messages=[], scope=RequestScope(user_id=1, guild_id=9, channel_id=10),
            request_text="Quote AAA and BBB",
        ))
        self.assertIsNone(reply.metrics)
        self.assertEqual(reply.reports[0].symbols, ("AAA", "BBB"))
        self.assertEqual(len(render_receipt_images(reply.answer, reply.receipts).images), 1)
        actions = reply_actions(reply)
        self.assertEqual(list(actions), ["refresh", "my_stocks", "performance", "drawdown", "relative", "why"])
        snapshot = SimpleNamespace(metrics={RECEIPTS_KEY: serialize_receipts(reply.reports)})
        self.assertEqual(actions, snapshot_actions(snapshot))

    async def test_save_and_quote_continues_after_receipt_and_delivers_exact_report(self):
        save = LLMToolCall("save", "watchlist", json.dumps({
            "action": "replace", "symbols": SYMBOLS, "finish": False,
        }))
        report = LLMToolCall("report", "market_report", '{"symbols":[],"session":"regular","finish":true}')
        for turns in ((chat_turn("", save), chat_turn("", report)), (chat_turn("", report, save),)):
            with self.subTest(turns=len(turns)):
                self.quotes.calls.clear()
                llm = ScriptedModel(*turns)
                orchestrator = ChatOrchestrator(settings=self.settings, llm_client=llm, tool_runner=ToolRunner(self.executor))
                reply, _ = await orchestrator.run(Conversation(
                    chat_model="fixture", messages=[{"role": "user", "content": "Save this list and quote it."}],
                    scope=RequestScope(user_id=1, guild_id=9, channel_id=10, source_message_id=100),
                    request_text="Save this list and quote it.",
                ), metrics={})
                self.assertEqual(len(turns), len(llm.calls))
                self.assertEqual(1, reply.text.count("Saved your watchlist"))
                self.assertCountEqual(SYMBOLS, self.quotes.calls)
                self.assertEqual(17, sum(line.startswith("- ") for line in reply.text.splitlines()))

    async def test_existing_database_migration_is_idempotent_and_preserves_settings(self):
        async with self.database.engine.begin() as connection:
            await connection.execute(text("ALTER TABLE user_settings DROP COLUMN market_watchlist"))
            await connection.execute(text("DELETE FROM schema_migrations WHERE name=:name"), {"name": WATCHLIST_SCHEMA_MIGRATION})
        await self.database.init_models()
        await self.database.init_models()
        async with self.database.session() as session:
            settings = await session.scalar(select(UserSettings).where(UserSettings.user_id == 1))
            self.assertTrue(settings.memory_enabled)
            self.assertIsNone(settings.market_watchlist)


class ReportRenderingTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_complete_fresh_reports_cancel_the_slower_feed(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def pending(symbol):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        stamp = int(NOW.timestamp())
        regular = YahooMarketSnapshot(symbol="AMD", currency="USD", market_state="REGULAR",
                                      regular_timestamp=stamp - 5, regular_price=103, regular_previous_close=100)
        extended = replace(regular, market_state="POST", regular_timestamp=stamp - 3600,
                           extended_session="post", extended_timestamp=stamp - 5, extended_price=109)
        for data, session, price in ((regular, "latest", 103), (extended, "post", 109)):
            started.clear()
            cancelled.clear()

            async def snapshot(symbol):
                await started.wait()
                return data

            report = await asyncio.wait_for(build_market_report(
                ("AMD",), primary=SimpleNamespace(get_market_quote=pending),
                yahoo=SimpleNamespace(get_market_snapshot=snapshot), requested_session=session, now=NOW,
            ), timeout=1)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(price, report.rows[0].price)
            self.assertEqual(103, report.rows[0].regular_price)

        primary = Quotes()
        for data, session in ((replace(regular, regular_previous_close=None), "regular"),
                              (replace(regular, regular_timestamp=stamp-901), "latest"),
                              (replace(regular, regular_timestamp=stamp+30), "latest"),
                              (replace(regular, currency=None), "latest"),
                              (replace(regular, symbol="GOOG"), "latest"),
                              (extended, "overnight"), (replace(extended, extended_timestamp=stamp-901), "latest")):
            primary.calls.clear()
            await build_market_report(("AMD",), primary=primary, now=NOW, requested_session=session,
                                      yahoo=SimpleNamespace(get_market_snapshot=AsyncMock(return_value=data)))
            self.assertEqual(["AMD"], primary.calls)
        inputs = await fetch_quote_inputs("AMD", primary=primary,
                                          yahoo=SimpleNamespace(get_market_snapshot=AsyncMock(return_value=regular)))
        self.assertEqual((101, 103), (inputs.primary.close, inputs.yahoo.regular_price))

    def test_yahoo_session_boundary_reproduces_incident_without_relabeling(self):
        before = datetime(2026, 10, 12, 7, 59, tzinfo=timezone.utc)
        after = datetime(2026, 10, 12, 8, 22, tzinfo=timezone.utc)
        fields = {"symbol": "NVDA", "currency": "USD", "exchangeTimezoneName": "America/New_York",
                  "regularMarketPrice": 200, "regularMarketTime": int(before.timestamp()) - 86400,
                  "overnightMarketPrice": 201, "overnightMarketTime": int(before.timestamp()) - 30,
                  "preMarketPrice": 202, "preMarketTime": int(after.timestamp()) - 30}
        with patch("nycti.yahoo.client._quote_page_result", return_value=fields):
            overnight = _parse_quote_page_market_snapshot("NVDA", "fixture", now=before)
            premarket = _parse_quote_page_market_snapshot("NVDA", "fixture", now=after)
        self.assertEqual("overnight", overnight.extended_session)
        self.assertEqual("pre", premarket.extended_session)
        strict = select_quote_row("NVDA", None, premarket, requested_session="overnight", now=after)
        latest = select_quote_row("NVDA", None, premarket, requested_session="latest", now=after)
        self.assertIsNone(strict.price)
        self.assertIn("premarket data is available", strict.unavailable)
        self.assertEqual(202, latest.price)
        self.assertEqual("premarket", latest.session)

    async def test_partial_failure_keeps_every_row_and_exact_direction(self):
        report = await build_market_report(("NVDA", "FAIL", "AMD"), requested_session="latest",
                                           primary=Quotes(), yahoo=None, now=NOW)
        rendered = render_market_report(report)
        self.assertEqual(2, report.success_count)
        self.assertIn("FAIL: unavailable", rendered)
        self.assertIn("$101.00 | +1.00% vs prev close $100.00", rendered)
        self.assertNotIn("Twelve Data", rendered)
        self.assertIn("\U0001f7e2 NVDA", rendered)
        self.assertNotIn("\x1b", rendered)

    def test_extended_session_uses_same_provider_basis_and_never_wrong_session(self):
        snapshot = YahooMarketSnapshot(symbol="NVDA", currency="USD", regular_price=200,
            regular_previous_close=190, regular_timestamp=int(NOW.timestamp()) - 3600,
            extended_price=198, extended_timestamp=int(NOW.timestamp()) - 30, extended_session="pre")
        row = select_quote_row("NVDA", quote(close=100), snapshot, requested_session="pre", now=NOW)
        self.assertEqual(-1, round(row.percent))
        self.assertIn("\U0001f534", render_quote(row))
        self.assertIn("vs close $200.00", render_quote(row))
        self.assertNotIn("Yahoo", render_quote(row))
        self.assertIn("vs regular close", render_quote(row, include_timestamps=True))
        unavailable = select_quote_row("NVDA", quote(), snapshot, requested_session="overnight", now=NOW)
        self.assertIsNone(unavailable.price)

    def test_stale_extended_quote_and_wrong_identity_are_not_reported_as_current(self):
        stale = YahooMarketSnapshot(symbol="NVDA", extended_price=198, extended_session="overnight",
                                    extended_timestamp=int(NOW.timestamp()) - 86400)
        self.assertIsNone(select_quote_row("NVDA", quote(), stale, requested_session="overnight", now=NOW).price)
        self.assertIsNone(select_quote_row("NVDA", quote("AMD"), None, requested_session="latest", now=NOW).price)
        stale_regular = YahooMarketSnapshot(symbol="NVDA", regular_price=20, regular_timestamp=int(NOW.timestamp()) - 86400)
        self.assertEqual(101, select_quote_row("NVDA", quote(), stale_regular, requested_session="latest", now=NOW).price)

    async def test_timeout_does_not_discard_other_provider_or_swallow_cancellation(self):
        started = asyncio.Event()

        async def hang(symbol):
            started.set()
            await asyncio.Event().wait()

        primary = SimpleNamespace(get_market_quote=hang)
        snapshot = YahooMarketSnapshot(symbol="NVDA", currency="USD", regular_price=99)
        yahoo = SimpleNamespace(get_market_snapshot=AsyncMock(return_value=snapshot))
        inputs = await fetch_quote_inputs("NVDA", primary=primary, yahoo=yahoo, timeout=0.02)
        self.assertIsInstance(inputs.primary_error, TimeoutError)
        self.assertIs(inputs.yahoo, snapshot)
        yahoo.get_market_snapshot.assert_awaited_once_with("NVDA")

        started.clear()
        task = asyncio.create_task(fetch_quote_inputs("NVDA", primary=primary, yahoo=None))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_yahoo_regular_fallback_survives_primary_failure(self):
        class Yahoo:
            async def get_market_snapshot(self, symbol):
                return YahooMarketSnapshot(symbol=symbol, currency="USD", regular_price=99,
                    regular_previous_close=100, regular_timestamp=int(NOW.timestamp()), market_state="REGULAR")
        report = await build_market_report(("FAIL",), requested_session="latest", primary=Quotes(), yahoo=Yahoo(), now=NOW)
        self.assertEqual(1, report.success_count)
        self.assertIn("-1.00% vs prev close $100.00", render_market_report(report))

    def test_overnight_comparison_shows_actual_close_not_another_provider_or_previous_day(self):
        snapshot = YahooMarketSnapshot(symbol="NVDA", currency="USD", regular_price=200,
            regular_previous_close=190, regular_timestamp=int(NOW.timestamp()) - 3600,
            extended_price=198, extended_timestamp=int(NOW.timestamp()) - 30, extended_session="overnight")
        row = select_quote_row("NVDA", quote(close=100), snapshot, requested_session="overnight", now=NOW)
        self.assertIn("$198.00 | -1.00% vs close $200.00 | overnight market", render_quote(row))
        self.assertNotIn("Yahoo", render_quote(row))
        self.assertNotIn("UTC", render_quote(row))
        self.assertIn("Yahoo", render_quote(row, include_timestamps=True))

    def test_missing_or_invalid_close_does_not_invent_reference_price(self):
        for close in (None, 0, -1, float("nan"), float("inf")):
            with self.subTest(close=close):
                snapshot = YahooMarketSnapshot(symbol="NVDA", currency="USD", regular_price=close,
                    regular_timestamp=int(NOW.timestamp()) - 3600, extended_price=198,
                    extended_timestamp=int(NOW.timestamp()) - 30, extended_session="overnight")
                row = select_quote_row("NVDA", quote(), snapshot, requested_session="overnight", now=NOW)
                self.assertIn("change unavailable", render_quote(row))
                self.assertNotIn("vs close", render_quote(row))

    def test_contracts_reject_owner_injection_malformed_lists_and_overflow(self):
        for value in ({"action": "get", "user_id": 2}, {"action": "replace", "symbols": {}},
                      {"action": "add_report", "symbols": ["NVDA"]},
                      {"action": "add_report", "message_id": 70},
                      {"action": "add_report", "user_id": 2},
                      {"action": "replace", "symbols": None}, {"action": []},
                      {"action": "replace", "symbols": ["NVDA"] * 41},
                      {"action": "replace", "symbols": ["some secret text"]}):
            self.assertIsNone(parse_watchlist(json.dumps(value)))
        self.assertIsNone(parse_market_report('{"session":"yesterday"}'))

    def test_ansi_complete_answer_does_not_request_continuation(self):
        answer = "```ansi\n\x1b[32m●\x1b[0m NVDA 101.00 +1.00%\n```"
        turn = SimpleNamespace(text=answer, finish_reason="stop", usage=SimpleNamespace(completion_tokens=100))
        self.assertFalse(should_continue_answer(turn, max_tokens=8192))
        self.assertTrue(looks_structurally_incomplete_answer(answer + "\nDetails: ["))
        self.assertTrue(looks_structurally_incomplete_answer("```ansi\n\x1b[32m unfinished"))
