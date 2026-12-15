import asyncio
from datetime import date, datetime, timedelta, timezone
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from nycti.chat.tools import parsing, schemas
from nycti.chat.tools.market import MarketResult
from nycti.chat.tools.stock_workflows import parse_market_report
from nycti.market_analysis import analyze_series, build_market_analysis, period_start
from nycti.market_data import build_market_report, market_batch
from nycti.market_reports import render_market_report
from nycti.twelvedata.models import TwelveDataTimeSeries, TwelveDataTimeSeriesPoint
from nycti.yahoo.models import YahooMarketSnapshot


NOW = datetime(2026, 11, 13, 20, tzinfo=timezone.utc)
START = date(2026, 10, 13)


def series(**kwargs):
    value = TwelveDataTimeSeries("AAA", None, None, None, "USD", "1day", [
        TwelveDataTimeSeriesPoint("2026-11-13", close=90, high=95),
        TwelveDataTimeSeriesPoint("2026-10-14", close=110, high=120),
        TwelveDataTimeSeriesPoint("2026-10-13", close=100, high=105),
    ])
    return replace(value, **kwargs)


class MarketAnalysisTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_isolates_errors_and_keeps_first_seen_order(self):
        calls = []
        async def read(symbol, remaining):
            calls.append(symbol)
            if symbol == "BAD":
                raise ValueError("bad provider row")
            return symbol

        rows = await market_batch(("B", "BAD", "A", "B"), read, concurrency=2, timeout=1,
                                  unavailable=lambda symbol, reason: f"{symbol}: {reason}")
        self.assertEqual(("B", "BAD: provider recovery failed", "A"), rows)
        self.assertCountEqual(["B", "BAD", "A"], calls)

    async def test_cancel_drains_running_requests_and_skips_waiters(self):
        started = asyncio.Event()
        stopped = []
        async def read(symbol, remaining):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.append(symbol)

        task = asyncio.create_task(market_batch(("A", "B"), read, concurrency=1, timeout=10,
                                                unavailable=lambda symbol, reason: None))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(["A"], stopped)

    def test_returns_and_drawdown_do_not_mix_live_and_adjusted_prices(self):
        for view, expected in (("performance", -10), ("drawdown", -25)):
            row = analyze_series("AAA", series(), view=view, start=START, end=NOW.date())
            self.assertAlmostEqual(expected, row.percent)
            self.assertEqual(90, row.price)
            self.assertEqual("split-adjusted", row.adjustment)

    def test_missing_anchor_stale_wrong_identity_and_invalid_prices_remain_unavailable(self):
        for value in (series(symbol="BBB"), series(interval="1week"),
                      series(values=series().values[:2]),
                      series(values=[replace(point, close=float("nan")) for point in series().values]),
                      series(values=[*series().values, series().values[0]]),
                      series(values=series().values[1:])):
            row = analyze_series("AAA", value, view="performance", start=START, end=NOW.date())
            self.assertIsNone(row.percent)
            self.assertTrue(row.unavailable)

    async def test_valuation_ranks_only_requested_basket_with_partial_currency_groups(self):
        async def snapshot(symbol):
            return YahooMarketSnapshot(symbol=symbol, currency="EUR" if symbol == "CCC" else "USD",
                regular_timestamp=int(NOW.timestamp()), market_cap={"AAA": 1e12, "BBB": 2e12, "CCC": 3e12}.get(symbol))
        provider = SimpleNamespace(get_market_snapshot=AsyncMock(side_effect=snapshot))
        report = await build_market_analysis(("AAA", "BAD", "BBB", "CCC"), view="valuation", period="1mo",
            executor=SimpleNamespace(yahoo_finance_client=provider), now=NOW)
        self.assertEqual(3, report.success_count)
        self.assertIn("requested basket", render_market_report(report))
        self.assertIn("within each currency", render_market_report(report))
        self.assertLess(render_market_report(report).index("BBB:"), render_market_report(report).index("AAA:"))
        self.assertIn("BAD: unavailable", render_market_report(report))
        self.assertEqual(["AAA", "BAD", "BBB", "CCC"], [row.symbol for row in report.rows])

    async def test_valuation_rejects_stale_future_nonfinite_and_wrong_identity(self):
        for snapshot in (
            YahooMarketSnapshot("AAA", currency="USD", market_cap=1e12, regular_timestamp=int((NOW - timedelta(days=8)).timestamp())),
            YahooMarketSnapshot("AAA", currency="USD", market_cap=1e12, regular_timestamp=int((NOW + timedelta(hours=1)).timestamp())),
            YahooMarketSnapshot("AAA", currency="USD", market_cap=float("inf"), regular_timestamp=int(NOW.timestamp())),
            YahooMarketSnapshot("BBB", currency="USD", market_cap=1e12, regular_timestamp=int(NOW.timestamp())),
        ):
            report = await build_market_analysis(("AAA",), view="valuation", period="1mo",
                executor=SimpleNamespace(yahoo_finance_client=SimpleNamespace(get_market_snapshot=AsyncMock(return_value=snapshot))), now=NOW)
            self.assertEqual(0, report.success_count)

    async def test_deadline_retains_completed_feed_and_drains_the_slow_one(self):
        stopped = asyncio.Event()

        async def slow(symbol):
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        yahoo = SimpleNamespace(get_market_snapshot=AsyncMock(return_value=YahooMarketSnapshot(
            "AAA", currency="USD", regular_price=100, regular_timestamp=int(NOW.timestamp()))))
        with patch("nycti.market_data.REPORT_TIMEOUT_SECONDS", 0.05):
            report = await asyncio.wait_for(build_market_report(
                ("AAA",), requested_session="regular", primary=SimpleNamespace(get_market_quote=slow),
                yahoo=yahoo, now=NOW,
            ), timeout=1)
        self.assertTrue(stopped.is_set())
        self.assertEqual(100, report.rows[0].price)

    async def test_quote_fetch_partial_failure_does_not_discard_valid_alternate(self):
        yahoo = SimpleNamespace(get_market_snapshot=AsyncMock(return_value=YahooMarketSnapshot(
            "AAA", currency="USD", regular_price=100, regular_timestamp=int(NOW.timestamp()))))
        report = await build_market_report(("AAA",), requested_session="regular",
            primary=SimpleNamespace(get_market_quote=AsyncMock(side_effect=OSError("offline"))), yahoo=yahoo, now=NOW)
        self.assertEqual(100, report.rows[0].price)

    def test_analysis_contract_bounds_and_default_quote_compatibility(self):
        import json
        self.assertEqual("quotes", parse_market_report("{}").view)
        # Responses strict schemas require optional fields with null when unused.
        live_payload = '{"symbols":["NVDA","AMD"],"session":"latest","view":"quotes","period":null,"display":"image","finish":true}'
        self.assertEqual("1mo", parse_market_report(live_payload).period)
        nullable = parse_market_report('{"view":null,"period":null,"session":null,"display":null}')
        self.assertEqual(("quotes", "1mo", "latest", "image"),
                         (nullable.view, nullable.period, nullable.session, nullable.display))
        for value in ('{"view":"unknown"}', '{"view":"performance","period":"max"}',
                      '{"view":"drawdown","session":"overnight"}',
                      json.dumps({"view": "performance", "symbols": [f"T{i}" for i in range(21)]})):
            self.assertIsNone(parse_market_report(value))

    def test_calendar_period_and_weekend_anchor_are_explicit(self):
        self.assertEqual(date(2026, 2, 28), period_start(date(2026, 3, 31), "1mo"))
        self.assertEqual(date(2025, 12, 31), period_start(NOW.date(), "ytd"))
        value = series(values=[
            TwelveDataTimeSeriesPoint("2026-11-06", close=100, high=110),
            TwelveDataTimeSeriesPoint("2026-11-13", close=90, high=95)])
        row = analyze_series("AAA", value, view="performance", start=date(2026, 11, 7), end=NOW.date())
        self.assertEqual("2026-11-06", row.start_date)
        self.assertAlmostEqual(-10, row.percent)

    async def test_analysis_deadline_retains_fast_rows_and_cancels_slow_provider(self):
        cancelled = []
        async def history(symbol, **kwargs):
            if symbol == "SLOW":
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.append(symbol)
            return series(symbol=symbol)
        executor = SimpleNamespace(market_data_client=None,
            yahoo_finance_client=SimpleNamespace(get_price_history=history))
        with patch("nycti.market_analysis.ANALYSIS_TIMEOUT_SECONDS", 0.02):
            report = await build_market_analysis(("AAA", "SLOW", "BBB"), view="performance",
                period="1mo", executor=executor, now=NOW)
        self.assertEqual(2, report.success_count)
        self.assertIsNone(report.rows[1].percent)
        self.assertEqual(["SLOW"], cancelled)

    def test_composite_parsers_decode_only_once(self):
        for parser, payload in ((parsing.parse_web_search_arguments, '{"queries":["a"]}'),
                                (parsing.parse_price_history_arguments, '{"symbol":"AAA"}'),
                                (parsing.parse_annual_performance_arguments, '{"symbols":["AAA"]}')):
            with patch.object(schemas, "parse_json_object_payload", wraps=schemas.parse_json_object_payload) as decode:
                self.assertIsNotNone(parser(payload))
                self.assertEqual(1, decode.call_count)

    def test_boolean_coercion_remains_consistent_and_rejects_numbers(self):
        import json
        for value, expected in ((True, True), (None, False), ("yes", True), ("0", False), (0, None), (1, None), ("oops", None)):
            browser = parsing.parse_browser_extract_arguments(json.dumps({"url": "https://example.com", "headed": value}))
            context = parsing.parse_channel_context_arguments(json.dumps({"mode": "raw", "expand": value}))
            self.assertEqual(expected, browser.headed if browser else None)
            self.assertEqual(expected, context.expand if context else None)

    def test_quote_status_does_not_depend_on_presentation_words(self):
        self.assertTrue(MarketResult("A company called Not Configured", providers=("yahoo",)).success)
        self.assertFalse(MarketResult("Twelve Data market quote for: broken", status="http_error").success)
