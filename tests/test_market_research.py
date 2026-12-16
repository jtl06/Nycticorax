from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from nycti.chat.tools.market import single_quote
from nycti.market_models import MarketResult
from nycti.market_research import QuoteResearch, format_quote_evidence
from nycti.twelvedata.formatting import format_market_quote_message, format_symbol_suggestions_message
from nycti.twelvedata.models import (
    TwelveDataAPIKeyMissingError, TwelveDataDataError, TwelveDataHTTPError, TwelveDataQuote, TwelveDataSymbolMatch,
)
from nycti.yahoo import (
    YahooExtendedHoursQuote, YahooFinanceHTTPError, YahooMarketSnapshot, format_yahoo_current_session_quote_message,
    format_yahoo_extended_hours_message, format_yahoo_market_snapshot_message,
)

NOW = int(datetime.now(timezone.utc).timestamp())
FALLBACK_NOTE = "\nPrimary quote provider was unavailable; using Yahoo's current session data."


def _primary(**overrides) -> TwelveDataQuote:
    values = dict(symbol="AAA", name="Alpha", exchange="NASDAQ", instrument_type="Common Stock", currency="USD",
                  datetime="2026-12-14 16:00:00", close=100.0, previous_close=98.0, change=2.0,
                  percent_change=2.04, is_market_open=False)
    return TwelveDataQuote(**(values | overrides))


def _extended(**overrides) -> YahooExtendedHoursQuote:
    values = dict(symbol="AAA", price=103.0, timestamp=NOW - 60, session="post", currency="USD",
                  exchange_name="NMS", timezone_name="America/New_York", market_state="POST",
                  regular_price=101.0, regular_timestamp=NOW - 3600)
    return YahooExtendedHoursQuote(**(values | overrides))


def _snapshot(**overrides) -> YahooMarketSnapshot:
    values = dict(symbol="AAA", currency="USD", exchange_name="NasdaqGS", timezone_name="America/New_York",
                  market_state="REGULAR", regular_price=101.0, regular_previous_close=99.0,
                  regular_change=2.0, regular_percent_change=2.02, regular_timestamp=NOW - 3600,
                  market_cap=1e12, shares_outstanding=1e10)
    return YahooMarketSnapshot(**(values | overrides))


class QuoteEvidenceFormattingTests(unittest.TestCase):
    def test_conflicting_extended_quote_leads_and_overrides_primary_price_details(self) -> None:
        primary, extended, snapshot = _primary(), _extended(), _snapshot()
        result = format_quote_evidence(QuoteResearch("AAA", primary=primary, snapshot=snapshot, extended=extended))

        expected = (
            format_yahoo_extended_hours_message(extended, regular_close=100.0) + "\n\n"
            + format_market_quote_message(primary, include_price_details=False)
            + "\nProvider reconciliation: Yahoo's same-page regular and extended-hours prices override"
            " the conflicting Twelve Data price fields.\n\n" + format_yahoo_market_snapshot_message(snapshot)
        )
        self.assertEqual(expected, result.content)
        self.assertEqual(MarketResult(expected, providers=("twelvedata", "yahoo"), timestamp_count=2,
                                      market_state_count=1, valuation_count=1), result)

    def test_matching_extended_quote_keeps_primary_price_details(self) -> None:
        primary, extended = _primary(), _extended(regular_price=100.004, market_state=None)
        result = format_quote_evidence(QuoteResearch("AAA", primary=primary, extended=extended))

        self.assertEqual(format_yahoo_extended_hours_message(extended, regular_close=100.0) + "\n\n"
                         + format_market_quote_message(primary), result.content)
        self.assertEqual((2, 0, 0), (result.timestamp_count, result.market_state_count, result.valuation_count))

    def test_failed_extended_lookup_is_a_warning_on_a_successful_primary_quote(self) -> None:
        warning = "Yahoo Finance extended-hours fallback for `AAA` failed: blocked"
        result = format_quote_evidence(QuoteResearch("AAA", primary=_primary(), warnings=(warning,)))

        self.assertEqual(format_market_quote_message(_primary()) + "\n\n" + warning, result.content)
        self.assertTrue(result.success)
        self.assertEqual(warning, result.warning)
        self.assertEqual(("twelvedata",), result.providers)

    def test_snapshot_fallback_counts_extended_and_regular_timestamps_with_valuation(self) -> None:
        snapshot = _snapshot(market_state="POST")
        extended = _extended(regular_price=snapshot.regular_price)
        result = format_quote_evidence(QuoteResearch(
            "AAA", primary_error=TwelveDataHTTPError("quota"), snapshot=snapshot, extended=extended, fallback="snapshot",
        ))

        self.assertEqual(format_yahoo_extended_hours_message(extended, regular_close=101.0) + FALLBACK_NOTE
                         + "\n\n" + format_yahoo_market_snapshot_message(snapshot), result.content)
        self.assertEqual(MarketResult(result.content, providers=("yahoo",), timestamp_count=2,
                                      market_state_count=1, valuation_count=1), result)

    def test_snapshot_fallback_without_extended_uses_current_session(self) -> None:
        snapshot = _snapshot(market_cap=None, shares_outstanding=None)
        result = format_quote_evidence(QuoteResearch("AAA", snapshot=snapshot, fallback="snapshot"))

        self.assertEqual(format_yahoo_current_session_quote_message(snapshot) + FALLBACK_NOTE, result.content)
        self.assertEqual((1, 1, 0), (result.timestamp_count, result.market_state_count, result.valuation_count))

    def test_extended_lookup_fallback_omits_snapshot_valuation(self) -> None:
        extended = _extended()
        result = format_quote_evidence(QuoteResearch(
            "AAA", primary_error=TwelveDataHTTPError("quota"), snapshot=_snapshot(regular_timestamp=None),
            extended=extended, fallback="extended",
        ))

        self.assertEqual(format_yahoo_extended_hours_message(extended, regular_close=None) + FALLBACK_NOTE,
                         result.content)
        self.assertEqual(MarketResult(result.content, providers=("yahoo",), timestamp_count=1, market_state_count=1),
                         result)

    def test_primary_failures_report_only_the_primary_error(self) -> None:
        warning = "Yahoo Finance extended-hours fallback for `AAA` failed: blocked"
        cases = (
            (TwelveDataAPIKeyMissingError(), "missing_key", "Market quote failed because TWELVE_DATA_API_KEY is not configured."),
            (TwelveDataDataError("bad"), "data_error",
             "Market quote for `AAA` failed because the Twelve Data response was malformed."),
            (None, "data_error", "Market quote for `AAA` failed because the Twelve Data response was malformed."),
            (TwelveDataHTTPError(" quota "), "http_error", "Market quote for `AAA` failed: quota"),
            (TwelveDataHTTPError(""), "http_error",
             "Market quote for `AAA` failed because the Twelve Data request failed."),
        )
        for error, status, content in cases:
            with self.subTest(error=error):
                result = format_quote_evidence(QuoteResearch("aaa", primary_error=error, warnings=(warning,)))
                self.assertEqual(MarketResult(content, status), result)

    def test_symbol_suggestions_take_precedence_over_a_usable_snapshot(self) -> None:
        matches = (TwelveDataSymbolMatch("AAA.L", "Alpha", "LSE", "Common Stock", "United Kingdom"),)
        result = format_quote_evidence(QuoteResearch(
            "aaa", primary_error=TwelveDataHTTPError("symbol not found"), snapshot=_snapshot(),
            fallback="snapshot", suggestions=matches,
        ))

        self.assertEqual(MarketResult(format_symbol_suggestions_message("AAA", list(matches)), "symbol_suggestions"),
                         result)


class SingleQuoteLookupTests(unittest.IsolatedAsyncioTestCase):
    def _runtime(self, *, primary=None, primary_error=None, snapshot=None, extended=None, extended_error=None):
        market = SimpleNamespace(
            get_market_quote=AsyncMock(return_value=primary, side_effect=primary_error),
            search_symbols=AsyncMock(return_value=[]),
        )
        yahoo = SimpleNamespace(
            get_market_snapshot=AsyncMock(return_value=snapshot),
            get_extended_hours_quote=AsyncMock(return_value=extended, side_effect=extended_error),
        )
        return SimpleNamespace(market_data_client=market, yahoo_finance_client=yahoo)

    async def test_fresh_snapshot_extended_price_avoids_a_second_yahoo_call(self) -> None:
        snapshot = _snapshot(market_state="POST", extended_price=103.0, extended_timestamp=NOW - 60,
                             extended_session="post")
        runtime = self._runtime(primary=_primary(), snapshot=snapshot)

        result = await single_quote(runtime, symbol="AAA")

        self.assertTrue(result.content.startswith("Yahoo Finance extended-hours fallback for: AAA"))
        self.assertIn("Provider reconciliation:", result.content)
        self.assertEqual(("twelvedata", "yahoo"), result.providers)
        self.assertEqual((2, 1, 1), (result.timestamp_count, result.market_state_count, result.valuation_count))
        runtime.yahoo_finance_client.get_extended_hours_quote.assert_not_awaited()

    async def test_stale_snapshot_extended_price_falls_back_to_one_extended_lookup(self) -> None:
        snapshot = _snapshot(extended_price=103.0, extended_timestamp=NOW - 20 * 3600, extended_session="post",
                             regular_timestamp=NOW - 21 * 3600)
        runtime = self._runtime(primary=_primary(), snapshot=snapshot, extended=_extended())

        result = await single_quote(runtime, symbol="AAA")

        self.assertTrue(result.content.startswith("Yahoo Finance extended-hours fallback for: AAA | NMS"))
        self.assertIn("After-hours price: USD 103.0000", result.content)
        runtime.yahoo_finance_client.get_extended_hours_quote.assert_awaited_once_with("AAA")

    async def test_open_market_skips_extended_lookup_and_keeps_valuation(self) -> None:
        runtime = self._runtime(primary=_primary(is_market_open=True), snapshot=_snapshot())

        result = await single_quote(runtime, symbol="AAA")

        self.assertTrue(result.content.startswith("Twelve Data market quote for:"))
        self.assertIn("Market cap (regular-price basis):", result.content)
        self.assertEqual((1, 1, 1), (result.timestamp_count, result.market_state_count, result.valuation_count))
        runtime.yahoo_finance_client.get_extended_hours_quote.assert_not_awaited()

    async def test_failed_extended_lookup_on_successful_primary_is_reported_as_warning(self) -> None:
        runtime = self._runtime(primary=_primary(), extended_error=YahooFinanceHTTPError("blocked"))

        result = await single_quote(runtime, symbol="AAA")

        self.assertEqual("ok", result.status)
        self.assertEqual("Yahoo Finance extended-hours fallback for `AAA` failed: blocked", result.warning)
        self.assertTrue(result.content.endswith(result.warning))
        self.assertEqual(("twelvedata",), result.providers)

    async def test_primary_and_extended_failures_return_only_primary_error(self) -> None:
        runtime = self._runtime(primary_error=TwelveDataHTTPError("API credits exhausted."),
                                extended_error=YahooFinanceHTTPError("blocked"))

        result = await single_quote(runtime, symbol="AAA")

        self.assertEqual(MarketResult("Market quote for `AAA` failed: API credits exhausted.", "http_error"), result)
        runtime.market_data_client.search_symbols.assert_not_awaited()
        runtime.yahoo_finance_client.get_extended_hours_quote.assert_awaited_once_with("AAA")

    async def test_snapshot_fallback_after_primary_failure_skips_extended_lookup(self) -> None:
        runtime = self._runtime(primary_error=TwelveDataAPIKeyMissingError(), snapshot=_snapshot())

        result = await single_quote(runtime, symbol="AAA")

        self.assertIn("Yahoo Finance current-session fallback for: AAA", result.content)
        self.assertIn(FALLBACK_NOTE, result.content)
        self.assertEqual((("yahoo",), 1), (result.providers, result.valuation_count))
        runtime.yahoo_finance_client.get_extended_hours_quote.assert_not_awaited()

    async def test_lookup_style_error_returns_suggestions_before_yahoo_recovery(self) -> None:
        runtime = self._runtime(primary_error=TwelveDataHTTPError("Symbol not found."), snapshot=_snapshot())
        runtime.market_data_client.search_symbols.return_value = [
            TwelveDataSymbolMatch("AAA.L", "Alpha", "LSE", "Common Stock", "United Kingdom"),
        ]

        result = await single_quote(runtime, symbol="aaa")

        self.assertEqual("symbol_suggestions", result.status)
        runtime.market_data_client.search_symbols.assert_awaited_once_with("aaa")
        runtime.yahoo_finance_client.get_extended_hours_quote.assert_not_awaited()

    async def test_wrong_primary_or_failed_symbol_search_still_uses_matching_snapshot(self):
        mismatch = self._runtime(primary=_primary(symbol="BBB"), snapshot=_snapshot())
        no_search = self._runtime(primary_error=TwelveDataHTTPError("Symbol not found."), snapshot=_snapshot())
        no_search.market_data_client.search_symbols.side_effect = TimeoutError()
        for runtime in (mismatch, no_search):
            result = await single_quote(runtime, symbol="AAA")
            self.assertEqual(("yahoo",), result.providers)
            self.assertNotIn("BBB", result.content)

    async def test_unexpected_provider_errors_are_not_swallowed(self) -> None:
        with self.assertRaises(RuntimeError):
            await single_quote(self._runtime(primary_error=RuntimeError("bug")), symbol="AAA")


if __name__ == "__main__":
    unittest.main()
