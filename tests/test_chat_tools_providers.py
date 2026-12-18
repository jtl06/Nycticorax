from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
import json
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from nycti.chat.evidence import QuoteCoverage
from nycti.chat.tool_io import RequestScope, ToolOutcome, ToolStatus
from nycti.llm.tool_calls import LLMToolCall
from tool_fakes import offline_executor
from nycti.chat.tools.market import single_quote
from nycti.chat.tools.executor import ChatToolExecutor
from nycti.chat.tools.schemas import (
    EXTRACT_URL_TOOL_NAME,
    GET_CHANNEL_CONTEXT_TOOL_NAME,
    PRICE_HISTORY_TOOL_NAME,
    STOCK_QUOTE_TOOL_NAME,
    YOUTUBE_TRANSCRIPT_TOOL_NAME,
)
from nycti.twelvedata.models import (
    TwelveDataHTTPError, TwelveDataQuote, TwelveDataTimeSeries, TwelveDataTimeSeriesPoint,
)
from nycti.yahoo import YahooAnnualPerformance, YahooExtendedHoursQuote, YahooFinanceDataError, YahooMarketSnapshot


def _quote(symbol: str = "NVDA", **overrides) -> TwelveDataQuote:  # type: ignore[no-untyped-def]
    values = dict(symbol=symbol, name="NVIDIA Corp", exchange="NASDAQ", instrument_type="Common Stock",
                  currency="USD", datetime="2026-04-28 16:00:00", close=200.0, previous_close=198.0,
                  change=2.0, percent_change=1.01, is_market_open=False)
    return TwelveDataQuote(**(values | overrides))


def _primary(*, quote=None, error=None, history=None):  # type: ignore[no-untyped-def]
    """Primary-provider fake; quotes echo the requested symbol like the real client."""
    async def get_market_quote(symbol):  # type: ignore[no-untyped-def]
        if error is not None:
            raise error
        return replace(quote, symbol=symbol) if quote is not None else None

    return SimpleNamespace(get_market_quote=AsyncMock(side_effect=get_market_quote),
                           search_symbols=AsyncMock(return_value=[]),
                           get_price_history=AsyncMock(return_value=history))


def _yahoo(*, snapshot=None, extended=None):  # type: ignore[no-untyped-def]
    return SimpleNamespace(get_market_snapshot=AsyncMock(return_value=snapshot),
                           get_extended_hours_quote=AsyncMock(return_value=extended))


class _FakeHistoryChannel:
    def __init__(self, messages: list[object], source_message: object) -> None:
        self.messages = messages
        self.source_message = source_message

    async def fetch_message(self, message_id: int):  # type: ignore[no-untyped-def]
        return self.source_message

    async def history(self, *, limit: int, before: object, oldest_first: bool):  # type: ignore[no-untyped-def]
        selected = list(reversed(self.messages))[:limit]
        if oldest_first:
            selected = list(reversed(selected))
        for item in selected:
            yield item


class _FakeYouTubeTranscriptClient:
    enabled = True

    def __init__(self) -> None:
        from nycti.youtube.models import YouTubeTranscriptResponse, YouTubeTranscriptSegment

        self.calls: list[str] = []
        self.result = YouTubeTranscriptResponse(
            video_id="dQw4w9WgXcQ",
            requested_url="https://youtu.be/dQw4w9WgXcQ",
            transcript_url="https://video.google.com/timedtext?v=dQw4w9WgXcQ",
            language_code="en",
            language_name="English",
            is_generated=False,
            segments=[
                YouTubeTranscriptSegment(start_seconds=0.0, duration_seconds=3.0, text="Opening line"),
                YouTubeTranscriptSegment(start_seconds=3.0, duration_seconds=3.0, text="Focused chorus line"),
            ],
        )

    async def get_transcript(self, *, url: str):  # type: ignore[no-untyped-def]
        self.calls.append(url)
        return self.result


class _FakeTranscriptSummaryLLM:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def complete_chat(self, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(kwargs)
        return SimpleNamespace(
            text="The video opens briefly, then discusses the focused chorus line.",
            usage=SimpleNamespace(total_tokens=37),
        )


async def _execute_direct(executor: ChatToolExecutor, tool_name: str, arguments: str):  # type: ignore[no-untyped-def]
    return await executor.execute(
        tool_name=tool_name, arguments=arguments,
        scope=RequestScope(user_id=1),
    )


class ChatToolExecutorStockQuoteTests(unittest.IsolatedAsyncioTestCase):
    def _build_executor(self, market_data_client, yahoo_finance_client=None) -> ChatToolExecutor:  # type: ignore[no-untyped-def]
        return offline_executor(market_data_client=market_data_client, yahoo_finance_client=yahoo_finance_client)

    async def test_single_stock_quote_surfaces_provider_error_without_symbol_lookup_retry(self) -> None:
        market_data_client = _primary(error=TwelveDataHTTPError("API key is invalid."))
        executor = self._build_executor(market_data_client)

        result = (await single_quote(executor, symbol="SPX")).content

        self.assertEqual(result, "Market quote for `SPX` failed: API key is invalid.")
        market_data_client.search_symbols.assert_not_awaited()

    async def test_stock_quote_recovers_from_exhausted_primary_with_either_yahoo_source(self) -> None:
        extended = YahooExtendedHoursQuote(
            symbol="NVDA", price=205.50, timestamp=int(datetime.now(timezone.utc).timestamp()), session="post",
            currency="USD", exchange_name="NMS", timezone_name="America/New_York", market_state="POST",
            regular_price=201.00,
        )
        snapshot = YahooMarketSnapshot(
            symbol="NVDA", currency="USD", exchange_name="NasdaqGS", timezone_name="America/New_York",
            market_state="REGULAR", regular_price=206.55, regular_previous_close=203.28, regular_change=3.27,
            regular_percent_change=1.61, regular_timestamp=1_784_645_940,
        )
        for name, yahoo, expected in (
            ("extended lookup", _yahoo(extended=extended), ("After-hours price: USD 205.5000",)),
            ("regular snapshot", _yahoo(snapshot=snapshot), (
                "Yahoo Finance current-session fallback for: NVDA | NasdaqGS",
                "Regular-session price: USD 206.5500 +3.2700 (+1.61%)",
            )),
        ):
            with self.subTest(name):
                primary = _primary(error=TwelveDataHTTPError("You have run out of API credits for the current minute."))
                execution = await _execute_direct(
                    self._build_executor(primary, yahoo), STOCK_QUOTE_TOOL_NAME, '{"symbols":["NVDA"]}')

                self.assertEqual(ToolStatus.OK, execution.status)
                self.assertEqual(1, execution.metrics["stock_quote_success_symbol_count"])
                self.assertEqual("yahoo", execution.metrics["market_data_provider"])
                self.assertIn("Primary quote provider was unavailable", execution.content)
                for text in expected:
                    self.assertIn(text, execution.content)
                primary.search_symbols.assert_not_awaited()

    async def test_primary_feed_timeout_recovers_from_yahoo_snapshot(self) -> None:
        async def hang(symbol):  # type: ignore[no-untyped-def]
            await asyncio.Event().wait()

        snapshot = YahooMarketSnapshot(symbol="NVDA", currency="USD", market_state="REGULAR", regular_price=206.55,
                                       regular_timestamp=int(datetime.now(timezone.utc).timestamp()) - 60)
        executor = self._build_executor(SimpleNamespace(get_market_quote=hang), _yahoo(snapshot=snapshot))

        result = await asyncio.wait_for(single_quote(executor, symbol="NVDA", timeout=0.02), timeout=1)

        self.assertTrue(result.success)
        self.assertIn("Yahoo Finance current-session fallback for: NVDA", result.content)

    async def test_quote_batch_keeps_finished_symbols_when_one_hangs_or_crashes(self) -> None:
        cancelled = []

        async def get_market_quote(symbol):  # type: ignore[no-untyped-def]
            if symbol == "BAD":
                raise RuntimeError("provider bug")
            return _quote(symbol, is_market_open=symbol != "SLOW")

        async def get_extended_hours_quote(symbol):  # type: ignore[no-untyped-def]
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(symbol)

        yahoo = SimpleNamespace(get_market_snapshot=AsyncMock(return_value=None),
                                get_extended_hours_quote=get_extended_hours_quote)
        executor = self._build_executor(SimpleNamespace(get_market_quote=get_market_quote), yahoo)
        with patch("nycti.chat.tools.market.QUOTE_BATCH_TIMEOUT_SECONDS", 0.05):
            execution = await _execute_direct(executor, STOCK_QUOTE_TOOL_NAME, '{"symbols":["AAA","SLOW","BAD"]}')

        self.assertEqual(ToolStatus.OK, execution.status)
        self.assertEqual("mixed", execution.metrics["stock_quote_status"])
        self.assertEqual(1, execution.metrics["stock_quote_success_symbol_count"])
        self.assertIn("Twelve Data market quote for: NVIDIA Corp (AAA)", execution.content)
        self.assertIn("`SLOW` unavailable: batch deadline reached", execution.content)
        self.assertIn("`BAD` unavailable: provider recovery failed", execution.content)
        self.assertEqual(["SLOW"], cancelled)
        # Coverage survives partial failures independently of formatting and debug metrics.
        call = LLMToolCall("batch", STOCK_QUOTE_TOOL_NAME, '{"symbols":["AAA","SLOW","BAD"]}')
        stripped = replace(execution, metrics={}, content="")
        coverage = QuoteCoverage.from_outcomes([ToolOutcome(call, stripped)])
        self.assertEqual({"AAA", "SLOW", "BAD"}, coverage.attempted)
        self.assertEqual(("AAA",), coverage.complete)
        self.assertEqual(1, coverage.timestamped)

    async def test_annual_results_survive_malformed_history_and_a_stalled_ticker(self):
        stopped = asyncio.Event()

        async def history(symbol, *, start_year):
            if symbol == "SLOW":
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()
            if symbol == "BAD":
                raise YahooFinanceDataError("bad data")
            return YahooAnnualPerformance(symbol, symbol, "USD", None, (), "https://example.com")

        executor = self._build_executor(None, SimpleNamespace(get_annual_performance=history))
        with patch("nycti.chat.tools.market.ANNUAL_BATCH_TIMEOUT_SECONDS", 0.05):
            result = await asyncio.wait_for(_execute_direct(
                executor, "annual_perf", '{"symbols":["AAA","SLOW","BAD"]}',
            ), timeout=1)
        self.assertEqual(ToolStatus.OK, result.status)
        self.assertIn("annual performance for AAA", result.content)
        self.assertIn("`SLOW` unavailable: batch deadline reached", result.content)
        self.assertIn("`BAD` failed because Yahoo returned malformed history", result.content)
        self.assertTrue(stopped.is_set())

    async def test_execute_stock_quote_keeps_tool_call_count_separate_from_symbol_count(self) -> None:
        executor = self._build_executor(_primary(quote=_quote("SPX", name="S&P 500 Index", instrument_type="Index")))

        execution = await _execute_direct(executor, STOCK_QUOTE_TOOL_NAME, '{"symbols":["SPX","ES"]}')

        self.assertEqual(execution.metrics["stock_quote_count"], 1)
        self.assertEqual(execution.metrics["stock_quote_symbol_count"], 2)
        self.assertEqual(execution.metrics["stock_quote_success_symbol_count"], 2)

    async def test_single_stock_quote_starts_primary_and_yahoo_concurrently(self) -> None:
        primary_started = asyncio.Event()
        yahoo_started = asyncio.Event()

        async def get_market_quote(symbol):  # type: ignore[no-untyped-def]
            primary_started.set()
            await asyncio.wait_for(yahoo_started.wait(), timeout=1)
            return _quote(symbol, is_market_open=True)

        async def get_market_snapshot(symbol):  # type: ignore[no-untyped-def]
            yahoo_started.set()
            await asyncio.wait_for(primary_started.wait(), timeout=1)
            return YahooMarketSnapshot(symbol=symbol, market_state="REGULAR", regular_price=200.0,
                                       market_cap=4_800_000_000_000)

        executor = self._build_executor(SimpleNamespace(get_market_quote=get_market_quote),
                                        SimpleNamespace(get_market_snapshot=get_market_snapshot))

        result = await asyncio.wait_for(single_quote(executor, symbol="NVDA"), timeout=2)

        self.assertTrue(primary_started.is_set())
        self.assertTrue(yahoo_started.is_set())
        self.assertIn("Twelve Data market quote for: NVIDIA Corp (NVDA)", result.content)

    async def test_single_stock_quote_tries_yahoo_when_market_open_is_unknown(self) -> None:
        primary = _primary(quote=_quote("STX", name="Seagate Technology Holdings plc", close=595.86,
                                        previous_close=595.86, change=None, percent_change=None, is_market_open=None))
        yahoo = _yahoo(extended=YahooExtendedHoursQuote(
            symbol="STX", price=579.31, timestamp=1_777_410_092, session="post", currency="USD",
            exchange_name="NMS", timezone_name="America/New_York", market_state="POST",
        ))
        executor = self._build_executor(primary, yahoo)

        with patch("nycti.chat.tools.market.datetime", wraps=datetime) as datetime_mock:
            datetime_mock.now.return_value = datetime(2026, 4, 28, 17, 15, tzinfo=ZoneInfo("America/New_York"))
            result = (await single_quote(executor, symbol="STX")).content

        self.assertIn("Yahoo Finance extended-hours fallback for: STX | NMS", result)
        self.assertIn("After-hours price: USD 579.3100", result)
        yahoo.get_extended_hours_quote.assert_awaited_once_with("STX")

    async def test_execute_price_history_exposes_metrics(self) -> None:
        executor = self._build_executor(_primary(history=TwelveDataTimeSeries(
            "SPY", "SPDR S&P 500 ETF Trust", "NYSE", "ETF", "USD", "1day",
            [TwelveDataTimeSeriesPoint(datetime="2026-04-09", close=679.86)],
        )))

        execution = await _execute_direct(
            executor, PRICE_HISTORY_TOOL_NAME, '{"symbol":"SPY","interval":"1day","outputsize":5}'
        )

        self.assertEqual(execution.metrics["price_history_count"], 1)
        self.assertEqual(execution.metrics["price_history_symbol"], "SPY")
        self.assertEqual(execution.metrics["price_history_mode"], "recent")
        self.assertEqual(execution.metrics["price_history_interval"], "1day")
        self.assertEqual(execution.metrics["price_history_status"], "ok")

    async def test_execute_price_history_extrema_processes_without_raw_candles(self) -> None:
        market_data_client = _primary(history=TwelveDataTimeSeries(
            "INTC", "Intel Corporation", "NASDAQ", "Common Stock", "USD", "1day", [
                TwelveDataTimeSeriesPoint(datetime="2026-07-15", high=109.49, low=99.20, close=100.72),
                TwelveDataTimeSeriesPoint(datetime="2026-06-30", high=142.35, low=136.00, close=140.94),
            ],
        ))
        executor = self._build_executor(market_data_client)

        execution = await _execute_direct(
            executor,
            PRICE_HISTORY_TOOL_NAME,
            '{"symbol":"INTC","mode":"extrema","interval":null,"outputsize":null,"start_date":null,"end_date":null}',
        )

        self.assertEqual(execution.status, ToolStatus.OK)
        self.assertEqual(execution.metrics["price_history_mode"], "extrema")
        self.assertIn("Highest intraday: USD 142.3500 on 2026-06-30", execution.content)
        self.assertIn("raw candles were not sent to the model", execution.content)
        self.assertNotIn("Recent candles:", execution.content)
        self.assertEqual(5000, market_data_client.get_price_history.await_args.kwargs["outputsize"])

    async def test_execute_get_channel_context_raw_fetches_older_window(self) -> None:
        messages = [
            SimpleNamespace(
                id=index,
                content=f"message {index}",
                attachments=[],
                author=SimpleNamespace(display_name=f"user{index}"),
                created_at=datetime(2026, 4, 12, 20, index, tzinfo=timezone.utc),
            )
            for index in range(8)
        ]
        source_message = SimpleNamespace(id=99)
        channel = _FakeHistoryChannel(messages, source_message)
        executor = offline_executor(
            settings=SimpleNamespace(channel_context_limit=2, openai_memory_model="cheap-model"),
            bot=SimpleNamespace(get_channel=lambda channel_id: channel),
        )

        execution = await executor.execute(
            tool_name=GET_CHANNEL_CONTEXT_TOOL_NAME,
            arguments='{"mode":"raw","multiplier":1}',
            scope=RequestScope(user_id=1, guild_id=1, channel_id=123, source_message_id=99,
                               context_message_ids=frozenset({6, 7})),
        )

        self.assertIn("Older Discord channel context (raw", execution.content)
        self.assertIn("Do not paste this block verbatim", execution.content)
        self.assertIn("Per-line text cap: 280 chars", execution.content)
        self.assertIn("user1: message 1", execution.content)
        self.assertIn("user5: message 5", execution.content)
        self.assertNotIn("user6: message 6", execution.content)
        self.assertEqual(execution.metrics["channel_context_mode"], "raw")
        self.assertEqual(execution.metrics["channel_context_status"], "ok")
        self.assertEqual(execution.metrics["channel_context_expand"], "no")

    async def test_focused_history_is_attributed_bounded_and_skips_model_summary(self):
        speaker = SimpleNamespace(display_name="Member A", name="pilot", id=8)
        other = SimpleNamespace(display_name="Member B", id=9)
        messages = [
            SimpleNamespace(id=i, content=text, attachments=[], author=author)
            for i, (author, text) in enumerate([
                (speaker, "blue lantern meetup at 7"), (other, "blue lantern meetup at 9"),
                *[(speaker, "lantern") for _ in range(12)], (speaker, "unrelated"),
            ])
        ]
        channel = _FakeHistoryChannel(messages, SimpleNamespace(id=99))
        llm = SimpleNamespace(complete_chat=AsyncMock())
        executor = offline_executor(
            settings=SimpleNamespace(channel_context_limit=2), bot=SimpleNamespace(get_channel=lambda _: channel),
            llm_client=llm,
        )
        scope = RequestScope(user_id=1, guild_id=1, channel_id=123, source_message_id=99)
        for name in ("member a", "@Pilot", "<@!8>"):
            result = await executor.execute(
                tool_name=GET_CHANNEL_CONTEXT_TOOL_NAME,
                arguments=json.dumps({"mode": "search", "speaker": name, "query": "Blue Lantern"}), scope=scope,
            )
            self.assertIn("Older Discord channel context (search", result.content)
            self.assertIn("Member A: blue lantern meetup at 7", result.content)
            self.assertNotIn("at 9", result.content)
            self.assertNotIn("unrelated", result.content)
            self.assertEqual(10, result.content.count("Member A:"))
        miss = await executor.execute(
            tool_name=GET_CHANNEL_CONTEXT_TOOL_NAME, arguments='{"mode":"search","query":"missing"}', scope=scope,
        )
        self.assertEqual(ToolStatus.EMPTY, miss.status)
        self.assertIn("bounded", miss.content)
        llm.complete_chat.assert_not_called()

    async def test_summary_skips_short_samples_and_keeps_authorized_lines_on_timeout(self):
        model = SimpleNamespace(complete_chat=AsyncMock())
        executor = offline_executor(
            settings=SimpleNamespace(channel_context_limit=12, openai_memory_model="synthetic"),
            bot=SimpleNamespace(get_channel=lambda _: _FakeHistoryChannel([], SimpleNamespace(id=99))),
            llm_client=model,
        )
        scope = RequestScope(user_id=1, guild_id=1, channel_id=2, source_message_id=99)

        async def summary(lines):
            with patch("nycti.chat.tools.handlers.fetch_older_context_lines", AsyncMock(return_value=lines)):
                return await executor.execute(tool_name="channel_ctx", arguments='{"mode":"summary"}', scope=scope)

        latest = "Nova: gate C7"
        short = await summary([latest])
        self.assertIn(latest, short.content)
        self.assertEqual("direct", short.metrics["channel_context_summary"])
        model.complete_chat.assert_not_awaited()

        lines = ["Early: introductory notes", *["Pax: " + "x" * 200 for _ in range(40)], latest]
        with patch("nycti.chat.tools.handlers.HISTORY_TIMEOUT_SECONDS", 0.05):
            late = await summary(lines)
        self.assertEqual("timeout", late.metrics["channel_context_summary"])
        self.assertIn(latest, late.content)
        model.complete_chat.assert_not_awaited()

        async def slow(**kwargs):
            await asyncio.Event().wait()
        model.complete_chat.side_effect = slow
        with patch("nycti.chat.tools.handlers.SUMMARY_TIMEOUT_SECONDS", 0.01):
            partial = await summary(lines)
        self.assertEqual("ok", partial.status)
        self.assertEqual("timeout", partial.metrics["channel_context_summary"])
        self.assertIn("Partial sample", partial.content)
        self.assertIn(latest, partial.content)
        self.assertNotIn("Early:", partial.content)
        self.assertLess(len(partial.content), 3800)

        model.complete_chat.side_effect = None
        model.complete_chat.return_value = SimpleNamespace(text="They chose C7.", usage=SimpleNamespace(total_tokens=37))
        success = await summary(lines)
        self.assertIn("They chose C7.", success.content)
        self.assertEqual(37, success.metrics["channel_context_summary_tokens"])
        self.assertEqual(1, len(scope.usage_records))

    async def test_url_extract_reports_tavily_failure_without_secondary_fallback(self) -> None:
        from nycti.tavily.models import TavilyHTTPError

        tavily = SimpleNamespace(api_key="key", extract=AsyncMock(side_effect=TavilyHTTPError("down")))
        executor = offline_executor(tavily_client=tavily)

        execution = await executor.execute(
            tool_name=EXTRACT_URL_TOOL_NAME,
            arguments='{"url":"https://example.com/page","query":"example"}',
            scope=RequestScope(user_id=3, guild_id=1, channel_id=2, source_message_id=4),
        )

        self.assertEqual(ToolStatus.ERROR, execution.status)
        self.assertIn("Tavily request failed", execution.content)
        self.assertEqual("tavily", execution.metrics["url_extract_provider"])
        self.assertEqual(1, execution.metrics["url_extract_count"])
        tavily.extract.assert_awaited_once()

    async def test_transcript_is_usable_when_summary_model_is_offline(self):
        executor = offline_executor()
        executor.youtube_client = _FakeYouTubeTranscriptClient()
        executor.llm_client = SimpleNamespace(is_model_available=lambda model: False)
        result = await executor.execute(
            tool_name=YOUTUBE_TRANSCRIPT_TOOL_NAME, arguments='{"url":"https://youtu.be/dQw4w9WgXcQ","query":"chorus"}',
            scope=RequestScope(user_id=3, guild_id=1, channel_id=2, source_message_id=4),
        )
        self.assertEqual("ok", result.status)
        self.assertEqual("ok", result.metrics["youtube_transcript_status"])
        self.assertIn("Focused chorus line", result.content)

    async def test_execute_youtube_transcript_tool_uses_youtube_client(self) -> None:
        youtube_client = _FakeYouTubeTranscriptClient()
        llm_client = _FakeTranscriptSummaryLLM()
        executor = offline_executor(
            settings=SimpleNamespace(
                channel_context_limit=2,
                openai_memory_model="cheap-model",
                youtube_transcript_max_chars=2000,
            ),
            llm_client=llm_client, youtube_client=youtube_client,
        )

        execution = await executor.execute(
            tool_name=YOUTUBE_TRANSCRIPT_TOOL_NAME,
            arguments='{"url":"https://youtu.be/dQw4w9WgXcQ","query":"chorus"}',
            scope=RequestScope(user_id=3, guild_id=1, channel_id=2, source_message_id=4),
        )

        self.assertIn(
            "YouTube transcript summary for: https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            execution.content,
        )
        self.assertIn("Focus: chorus", execution.content)
        self.assertIn("focused chorus line", execution.content)
        self.assertEqual(youtube_client.calls, ["https://youtu.be/dQw4w9WgXcQ"])
        self.assertEqual(llm_client.calls[0]["model"], "cheap-model")
        self.assertEqual(llm_client.calls[0]["feature"], "youtube_transcript_summary")
        self.assertIn("Focused chorus line", llm_client.calls[0]["messages"][1]["content"])
        self.assertEqual(execution.metrics["youtube_transcript_count"], 1)
        self.assertEqual(execution.metrics["youtube_transcript_status"], "ok")
        self.assertEqual(execution.metrics["youtube_transcript_summary_tokens"], 37)


if __name__ == "__main__":
    unittest.main()
