from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from nycti.chat.tool_io import RequestScope, SearchRead, ToolStatus
from nycti.chat.tools.registry import TOOL_SPECS
from nycti.discord.reply_delivery import _render_reply
from nycti.market_analysis import build_market_analysis
from nycti.market_receipts import receipt_payload
from nycti.market_reports import MarketReceipt, render_market_report
from nycti.twelvedata.models import TwelveDataTimeSeries, TwelveDataTimeSeriesPoint
from nycti.yahoo.models import YahooMarketSnapshot

NOW = datetime(2026, 7, 10, 21, tzinfo=timezone.utc)
RELEASE = "https://ir.example.invalid/quarterly/results"
PREVIEW = "https://news.example.invalid/preview"
GUIDE = "Q4 outlook: revenue $6.4 billion plus or minus 1%."


class EarningsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = RequestScope(user_id=1, as_of=NOW)
        self.scope.opened_pages.update({
            RELEASE: ("Acme (ACME) reports Q3 FY2026 results",
                      "July 10, 2026. Acme reported revenue $6.30 billion; adjusted EPS $1.20. " + GUIDE),
            PREVIEW: ("ACME Q3 FY2026 preview", "Analysts expect $1.15 adjusted EPS and $6.20 billion revenue."),
        })
        self.snap = YahooMarketSnapshot("ACME", currency="USD", regular_price=100,
            regular_timestamp=int(NOW.timestamp())-3600, extended_price=97, extended_session="post",
            extended_timestamp=int(NOW.timestamp())-60)
        self.feed = AsyncMock(return_value=self.snap)
        self.runtime = SimpleNamespace(tavily_client=object(), yahoo_finance_client=SimpleNamespace(
            get_market_snapshot=self.feed))

    async def card(self, **args):
        payload = dict(symbol="ACME", period="Q3 FY2026", basis="Adjusted", release_url=RELEASE,
                       eps="1.20", revenue="6.30B", guidance=GUIDE, released="2026-07-10", estimate_url=PREVIEW,
                       expected_eps="1.15", expected_revenue="6.20B")
        return await TOOL_SPECS["earnings_card"].invoke(self.runtime, json.dumps(payload | args), self.scope)

    async def test_receipt_supports_png_sources_and_exact_text_fallback(self):
        result = await self.card()
        self.assertEqual((RELEASE, PREVIEW), result.provenance)
        self.assertTrue(result.terminal)
        self.assertIn("$1.20 vs $1.15", result.direct_reply)
        self.assertIn("$6.30B vs $6.20B", result.direct_reply)
        self.assertIn("AH: -3.00% vs close", result.direct_reply)
        self.assertIn(GUIDE, result.direct_reply)
        text, images = await _render_reply("", (result.receipt,), can_attach=True)
        self.assertEqual(("", 1), (text, len(images)))
        self.assertEqual((result.direct_reply, []), await _render_reply("", (result.receipt,), can_attach=False))
        self.assertEqual("text", (await self.card(display="text")).receipt.display)

    async def test_unopened_preview_wrong_ticker_quarter_scale_or_sign_never_become_a_report(self):
        for args in (dict(release_url=PREVIEW), dict(release_url=RELEASE + "/missing"), dict(symbol="OTHER"),
                     dict(period="Q4 FY2026"), dict(eps="-1.20", revenue="6.30M"),
                     dict(eps="1.20", basis="GAAP", revenue=None), dict(eps=None, revenue="6.4B")):
            with self.subTest(args=args):
                result = await self.card(**args)
                self.assertEqual(ToolStatus.EMPTY, result.status)
                self.assertFalse(result.receipt)
        self.feed.assert_not_awaited()

    async def test_exclude_mismatched_consensus_unrelated_move_and_unverified_guidance(self):
        self.scope.opened_pages[PREVIEW] = ("ACME Q1 2026", "Consensus $1.15 adjusted EPS and $6.20B revenue.")
        self.feed.return_value = replace(self.snap, extended_session="overnight")
        result = await self.card(guidance="Q4 outlook: revenue $7 billion.")
        self.assertEqual((RELEASE,), result.provenance)
        self.assertNotIn("1.15", result.direct_reply)
        self.assertIn("Outlook: Not verified", result.direct_reply)
        self.assertIn("AH: N/A", result.direct_reply)
        self.feed.return_value = self.snap
        self.scope = replace(self.scope, as_of=NOW + timedelta(days=2))
        self.assertIn("AH: N/A", (await self.card()).direct_reply)
        self.feed.assert_awaited_once()

    async def test_avoid_dates_as_eps_and_skip_outlooks_for_other_periods(self):
        title, content = self.scope.opened_pages[RELEASE]
        for outlook in ("Q1 FY2027 outlook: $8 billion", "Q4 FY2025 forecast: $9 billion",
                        "Full year guidance: $20 billion"):
            with self.subTest(outlook=outlook):
                self.scope.opened_pages[RELEASE] = (title, content.replace(GUIDE, outlook))
                result = await self.card(guidance=outlook, eps="2026")
                self.assertNotIn("$2026", result.direct_reply)
                self.assertIn("Outlook: Not verified", result.direct_reply)

    async def test_publish_date_is_not_a_fiscal_year_and_issuer_guide_is_not_consensus(self):
        self.scope.opened_pages.pop(PREVIEW)
        snippet = "Analysts expect $1.15 adjusted EPS. Previous guide: revenue $6.20 billion."
        for title, expected in (("ACME Q3 preview", "N/A"), ("ACME Q3 FY2026 preview", "$1.15")):
            self.scope.web_reads[()] = SearchRead(hits=frozenset({(PREVIEW, title, "2026-07-10", snippet)}))
            result = await self.card()
            self.assertIn("$1.20 vs " + expected, result.direct_reply)
            self.assertIn("$6.30B vs N/A", result.direct_reply)


class RelativeTests(unittest.IsolatedAsyncioTestCase):
    async def test_matching_windows_one_read_per_symbol_and_no_new_watchlist_members(self):
        async def daily(symbol, **kwargs):
            if symbol == "QQQ":
                raise TimeoutError
            closes = [("2026-07-09", 100), ("2026-07-10", {"SPY": 103, "SOXX": 99}.get(symbol, 105))]
            if symbol == "LAG":
                closes = [("2026-07-08", 100), ("2026-07-09", 101)]
            points = [TwelveDataTimeSeriesPoint(day, close=value) for day, value in closes]
            return TwelveDataTimeSeries(symbol, None, None, None, "EUR" if symbol == "FX" else "USD", "1day", points)

        provider = SimpleNamespace(get_price_history=AsyncMock(side_effect=daily))
        symbols = ("AAA", "LAG", "FX", "SPY")
        report = await build_market_analysis(symbols, view="relative", period="1d", primary=None, yahoo=provider,
                                             now=NOW + timedelta(days=2))
        self.assertEqual(6, provider.get_price_history.await_count)
        self.assertEqual(list(symbols), receipt_payload(MarketReceipt(report))["requested_symbols"])
        self.assertIn("AAA: +5.00% | vs SPY +2.00pp | vs QQQ N/A | vs SOXX +6.00pp", render_market_report(report))
        for row in report.rows[1:3]:
            self.assertTrue(all(value is None for value in row.relative_pp.values()))
        self.assertEqual(0.0, report.rows[-1].relative_pp["SPY"])
        self.assertEqual("2026-07-09", report.rows[0].start_date)
