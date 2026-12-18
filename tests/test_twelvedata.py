import asyncio
from io import BytesIO
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from nycti.twelvedata.client import (
    TWELVE_DATA_BASE_URL,
    TWELVE_DATA_USER_AGENT,
    TwelveDataClient,
)
from nycti.twelvedata.formatting import (
    format_market_quote_message,
    format_price_extrema_message,
    format_price_history_message,
    format_symbol_suggestions_message,
)
from nycti.twelvedata.models import (
    TwelveDataAPIKeyMissingError,
    TwelveDataHTTPError,
    TwelveDataRateLimitError,
    TwelveDataQuote,
    TwelveDataPriceExtrema,
    TwelveDataSymbolMatch,
    TwelveDataTimeSeries,
    TwelveDataTimeSeriesPoint,
)
from nycti.twelvedata.processing import process_price_extrema


def _extrema_summary() -> TwelveDataPriceExtrema:
    high = TwelveDataTimeSeriesPoint(datetime="2026-06-30", high=142.35, close=140.94)
    low = TwelveDataTimeSeriesPoint(datetime="2008-10-10", low=12.05, close=13.11)
    return TwelveDataPriceExtrema(
        symbol="INTC", name="Intel Corporation", exchange="NASDAQ", instrument_type="Common Stock",
        currency="USD", coverage_start="1980-03-17", coverage_end="2026-07-15", candle_count=11_681,
        highest_intraday=high, highest_close=high, lowest_intraday=low,
        latest=TwelveDataTimeSeriesPoint(datetime="2026-07-15", close=100.72),
        provider_request_count=3, coverage_complete=True,
    )


# name -> (message factory, required fragments, forbidden fragments)
FORMATTING_CASES = {
    "quote_core_fields": (
        lambda: format_market_quote_message(TwelveDataQuote(
            symbol="SPX", name="S&P 500 Index", exchange="CBOE", instrument_type="Index", currency="USD",
            datetime="2026-04-08 16:00:00", close=5234.12, previous_close=5200.00, change=34.12,
            percent_change=0.66, high=5240.00, low=5188.50, open=5195.00, volume=None, is_market_open=False)),
        ("Twelve Data market quote for: S&P 500 Index (SPX)", "Instrument: Index | CBOE",
         "Last price: USD 5234.1200", "Change: +34.1200 (+0.66%) vs prev close 5200.0000", "Market open: no"),
        (),
    ),
    "quote_us_session_elapsed_time": (
        lambda: format_market_quote_message(TwelveDataQuote(
            symbol="NVDA", name="NVIDIA Corporation", exchange="NASDAQ", instrument_type="Common Stock",
            currency="USD", datetime="2026-08-05 12:35:18", close=221.19, previous_close=211.95, change=9.24,
            percent_change=4.36, volume=12_000_000, is_market_open=True)),
        ("US regular-session timing: 12:35 ET", "elapsed since 09:30 ET: 3h 05m"),
        (),
    ),
    "symbol_suggestions_list_matches": (
        lambda: format_symbol_suggestions_message("ES=F", [TwelveDataSymbolMatch(
            symbol="ES", instrument_name="E-mini S&P 500", exchange="CME", instrument_type="Future",
            country="United States")]),
        ("could not quote `ES=F` directly", "`ES`: E-mini S&P 500 | Future | CME | United States"),
        (),
    ),
    "price_history_range_and_candles": (
        lambda: format_price_history_message(TwelveDataTimeSeries(
            symbol="SPY", name="SPDR S&P 500 ETF Trust", exchange="NYSE", instrument_type="ETF",
            currency="USD", interval="1day", values=[
                TwelveDataTimeSeriesPoint(datetime="2026-04-09", open=675.10, high=680.40, low=674.55,
                                          close=679.86, volume=98_765_432),
                TwelveDataTimeSeriesPoint(datetime="2026-04-08", open=672.00, high=676.00, low=670.20,
                                          close=675.35, volume=87_654_321),
            ])),
        ("Twelve Data price history for: SPDR S&P 500 ETF Trust (SPY)", "Series: 1day | ETF | NYSE",
         "Returned candles: 2", "Time range: 2026-04-08 -> 2026-04-09",
         "- 2026-04-09: close 679.8600 | open 675.1000 | high 680.4000 | low 674.5500 | volume 98,765,432"),
        (),
    ),
    "price_extrema_compact_with_explicit_coverage": (
        lambda: format_price_extrema_message(_extrema_summary()),
        ("Coverage: 1980-03-17 -> 2026-07-15", "Daily candles processed: 11,681",
         "Highest intraday: USD 142.3500 on 2026-06-30", "Processor: 3 provider request(s)"),
        ("Recent candles:",),
    ),
}

SPY_HISTORY_PAYLOAD = {
    "meta": {"symbol": "SPY", "interval": "1day", "currency": "USD", "exchange": "NYSE", "type": "ETF"},
    "values": [
        {"datetime": "2026-04-09", "open": "675.10", "high": "680.40", "low": "674.55", "close": "679.86",
         "volume": "98765432"},
        {"datetime": "2026-04-08", "open": "672.00", "high": "676.00", "low": "670.20", "close": "675.35",
         "volume": "87654321"},
    ],
}

# name -> (provider payload, client call, result extractor, expected values, URL fragment or None)
CLIENT_PARSE_CASES = {
    "quote_structured": (
        {"symbol": "SPX", "name": "S&P 500 Index", "exchange": "CBOE", "type": "Index", "currency": "USD",
         "datetime": "2026-04-08 16:00:00", "close": "5234.12", "previous_close": "5200.00", "change": "34.12",
         "percent_change": "0.66", "open": "5195.00", "high": "5240.00", "low": "5188.50",
         "is_market_open": "false"},
        lambda client: client.get_market_quote("spx"),
        lambda quote: (quote.symbol, quote.close),
        ("SPX", 5234.12),
        f"{TWELVE_DATA_BASE_URL}/quote?symbol=SPX&apikey=twelve-key",
    ),
    "quote_yahoo_forex_alias_JPY=X": (
        {"symbol": "USD/JPY", "name": "US Dollar / Japanese Yen", "exchange": "Forex", "type": "Forex",
         "close": "161.9893"},
        lambda client: client.get_market_quote("JPY=X"),
        lambda quote: quote.symbol,
        "USD/JPY",
        "symbol=USD%2FJPY",
    ),
    "quote_yahoo_forex_alias_USDJPY=X": (
        {"symbol": "USD/JPY", "name": "US Dollar / Japanese Yen", "exchange": "Forex", "type": "Forex",
         "close": "161.9893"},
        lambda client: client.get_market_quote("USDJPY=X"),
        lambda quote: quote.symbol,
        "USD/JPY",
        "symbol=USD%2FJPY",
    ),
    "search_symbols_matches": (
        {"data": [{"symbol": "ES", "instrument_name": "E-mini S&P 500", "exchange": "CME",
                   "instrument_type": "Future", "country": "United States"}]},
        lambda client: client.search_symbols("ES=F"),
        lambda matches: (matches[0].symbol, matches[0].instrument_type),
        ("ES", "Future"),
        None,
    ),
    "price_history_structured_series": (
        SPY_HISTORY_PAYLOAD,
        lambda client: client.get_price_history("spy", interval="1day", outputsize=2),
        lambda series: (series.symbol, series.interval, series.values[0].close),
        ("SPY", "1day", 679.86),
        f"{TWELVE_DATA_BASE_URL}/time_series?symbol=SPY&interval=1day&outputsize=2&apikey=twelve-key",
    ),
}


class TwelveDataFormattingTests(unittest.TestCase):
    def test_formatters_render_expected_fields(self) -> None:
        for name, (build, required, forbidden) in FORMATTING_CASES.items():
            with self.subTest(name):
                message = build()
                for fragment in required:
                    self.assertIn(fragment, message)
                for fragment in forbidden:
                    self.assertNotIn(fragment, message)


class TwelveDataProcessingTests(unittest.IsolatedAsyncioTestCase):
    async def test_extrema_processor_pages_and_reduces_exact_daily_values(self) -> None:
        def page(*points: TwelveDataTimeSeriesPoint) -> TwelveDataTimeSeries:
            return TwelveDataTimeSeries(
                symbol="INTC",
                name="Intel Corporation",
                exchange="NASDAQ",
                instrument_type="Common Stock",
                currency="USD",
                interval="1day",
                values=list(points),
            )

        pages = [
            page(
                TwelveDataTimeSeriesPoint(datetime="2026-03-01", high=100.0, low=85.0, close=90.0),
                TwelveDataTimeSeriesPoint(datetime="2026-02-01", high=80.0, low=70.0, close=75.0),
            ),
            page(
                TwelveDataTimeSeriesPoint(datetime="2026-01-01", high=120.0, low=105.0, close=110.0),
                TwelveDataTimeSeriesPoint(datetime="2025-12-01", high=70.0, low=60.0, close=65.0),
            ),
            page(
                TwelveDataTimeSeriesPoint(datetime="2025-11-01", high=60.0, low=50.0, close=55.0),
            ),
        ]
        requested_end_dates: list[str | None] = []

        async def fetch_page(end_date: str | None) -> TwelveDataTimeSeries:
            requested_end_dates.append(end_date)
            return pages.pop(0)

        summary = await process_price_extrema(
            fetch_page,
            start_date=None,
            end_date=None,
            page_size=2,
            max_pages=4,
        )

        self.assertEqual(requested_end_dates, [None, "2026-01-31", "2025-11-30"])
        self.assertEqual(summary.candle_count, 5)
        self.assertEqual(summary.highest_intraday.high, 120.0)
        self.assertEqual(summary.highest_close.close, 110.0)
        self.assertEqual(summary.lowest_intraday.low, 50.0)
        self.assertEqual(summary.provider_request_count, 3)
        self.assertTrue(summary.coverage_complete)


class TwelveDataClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_early_yahoo_finish_does_not_drop_a_late_credit_limit(self):
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()
        requests = []

        def fetch(url):
            requests.append(url)
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=2)
            return {"status": "error", "code": 429, "message": "busy"}

        client = TwelveDataClient("test-key", fetch_json=fetch)
        first = asyncio.create_task(client.get_market_quote("AMD"))
        try:
            await asyncio.wait_for(started.wait(), 1)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(first, 0.5)
            queued = asyncio.create_task(client.get_market_quote("MSFT"))
            await asyncio.sleep(0)
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
        finally:
            release.set()
        with self.assertRaisesRegex(TwelveDataRateLimitError, "cooldown"):
            await asyncio.wait_for(client.get_price_history("NVDA"), 1)
        self.assertEqual(1, len(requests))

    async def test_http_429_stops_followup_history_requests(self) -> None:
        client = TwelveDataClient("twelve-key")
        error = HTTPError("https://example.com", 429, "Too Many Requests", {}, BytesIO(b"busy"))
        with patch("nycti.market_transport.urlopen", side_effect=error) as fetch:
            with self.assertRaises(TwelveDataRateLimitError):
                await client.get_market_quote("AMD")
            with self.assertRaisesRegex(TwelveDataRateLimitError, "cooldown"):
                await client.get_price_history("NVDA", interval="1day", outputsize=5)
        fetch.assert_called_once()

    async def test_client_parses_provider_payloads_and_normalizes_request_urls(self) -> None:
        for name, (payload, call, extract, expected, url_fragment) in CLIENT_PARSE_CASES.items():
            with self.subTest(name):
                captured_urls: list[str] = []

                def fake_fetch(url: str, payload=payload, captured_urls=captured_urls) -> object:
                    captured_urls.append(url)
                    return payload

                client = TwelveDataClient("twelve-key", fetch_json=fake_fetch)
                self.assertEqual(expected, extract(await call(client)))
                self.assertEqual(1, len(captured_urls))
                if url_fragment is not None:
                    self.assertIn(url_fragment, captured_urls[0])

    async def test_missing_api_key_fails_fast(self) -> None:
        called = False

        def fake_fetch(url: str) -> object:
            nonlocal called
            called = True
            return {}

        client = TwelveDataClient(None, fetch_json=fake_fetch)
        with self.assertRaises(TwelveDataAPIKeyMissingError):
            await client.get_market_quote("SPX")
        self.assertFalse(called)

    def test_fetch_json_sync_wraps_transport_errors(self) -> None:
        cloudflare = (
            b'{"title":"Error 1010: Access denied","status":403,'
            b'"detail":"The site owner has blocked access based on your browser\\u0027s signature.",'
            b'"error_code":1010}'
        )
        cases = {
            "url_error": (lambda: URLError("boom"), None),
            "cloudflare_payload_summarized": (
                lambda: HTTPError(url="https://example.com", code=403, msg="Forbidden", hdrs=None,
                                  fp=BytesIO(cloudflare)),
                "Error 1010: Access denied: The site owner has blocked access based on your browser's signature.",
            ),
        }
        for name, (make_error, expected_message) in cases.items():
            with self.subTest(name):
                client = TwelveDataClient("twelve-key")
                with patch("nycti.market_transport.urlopen", side_effect=make_error()):
                    with self.assertRaises(TwelveDataHTTPError) as raised:
                        client._fetch_json_sync("https://example.com")
                if expected_message is not None:
                    self.assertEqual(expected_message, str(raised.exception))

    def test_fetch_json_sync_sends_browser_like_headers(self) -> None:
        captured_request = None

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return b'{"symbol":"SPX","close":"5234.12"}'

            @property
            def headers(self):
                class _Headers:
                    @staticmethod
                    def get_content_charset():
                        return "utf-8"

                return _Headers()

        def fake_urlopen(request, timeout):  # type: ignore[no-untyped-def]
            nonlocal captured_request
            captured_request = request
            return _Response()

        client = TwelveDataClient("twelve-key")
        with patch("nycti.market_transport.urlopen", side_effect=fake_urlopen):
            client._fetch_json_sync("https://example.com")

        assert captured_request is not None
        self.assertEqual(captured_request.headers["User-agent"], TWELVE_DATA_USER_AGENT)
        self.assertIn("application/json", captured_request.headers["Accept"])
        self.assertEqual(captured_request.headers["Accept-language"], "en-US,en;q=0.9")


if __name__ == "__main__":
    unittest.main()
