import json
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from nycti.yahoo import YahooFinanceClient, YahooFinanceNoExtendedHoursError
from nycti.yahoo.annual import format_annual_performance
from nycti.yahoo.formatting import (
    format_yahoo_extended_hours_message,
    format_yahoo_market_snapshot_message,
)
from nycti.yahoo.models import YahooExtendedHoursQuote, YahooMarketSnapshot


def _ny_datetime(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("America/New_York"))


def _quote_page_html(symbol: str, body: dict[str, object]) -> str:
    outer = {"body": json.dumps(body)}
    return (
        '<html><body><script type="application/json" '
        f'data-url="https://query1.finance.yahoo.com/v7/finance/quote?symbols={symbol}&overnightPrice=true">'
        f"{json.dumps(outer)}"
        "</script></body></html>"
    )


def _chart(meta: dict[str, object], timestamps: list[int], closes: list[float | None]) -> dict[str, object]:
    return {"meta": meta, "timestamp": timestamps, "indicators": {"quote": [{"close": closes}]}}


NVDA_REGULAR = {"regular": {"start": 1_776_758_600, "end": 1_776_782_800}}
SPY_PERIODS = {
    "pre": {"start": 1_780_905_600, "end": 1_780_925_400},
    "regular": {"start": 1_780_925_400, "end": 1_780_948_800},
    "post": {"start": 1_780_948_800, "end": 1_780_963_200},
}
SMCI_PRE = {"preMarketPrice": {"raw": 35.52, "fmt": "35.52"}, "preMarketTime": {"raw": 1_781_098_199, "fmt": "9:29AM EDT"}}
SMCI_POST = {"postMarketPrice": {"raw": 29.13, "fmt": "29.13"}, "postMarketTime": {"raw": 1_781_128_103, "fmt": "5:48PM EDT"}}

# Each case: quote-page result (optional), chart result (optional; None forbids the chart endpoint),
# client clock (optional), and expected quote fields (None means no extended-hours quote is allowed).
EXTENDED_HOURS_CASES = {
    "page_prefers_overnight_price": dict(
        symbol="spy",
        page={
            "symbol": "SPY", "currency": "USD", "fullExchangeName": "NYSEArca",
            "exchangeTimezoneName": "America/New_York",
            "overnightMarketPrice": {"raw": 737.76, "fmt": "737.76"},
            "overnightMarketTime": {"raw": 1_780_899_941, "fmt": "6:25AM UTC"},
            "postMarketPrice": {"raw": 735.01, "fmt": "735.01"},
            "postMarketTime": {"raw": 1_780_703_999, "fmt": "7:59PM EDT"},
        },
        now=_ny_datetime(2026, 6, 8, 21, 0),
        text_urls=["https://finance.yahoo.com/quote/SPY/"],
        expected=dict(symbol="SPY", session="overnight", price=737.76, timestamp=1_780_899_941, exchange_name="NYSEArca"),
    ),
    "page_post_state_uses_postmarket": dict(
        symbol="SMCI",
        page={
            "symbol": "SMCI", "currency": "USD", "fullExchangeName": "NasdaqGS",
            "exchangeTimezoneName": "America/New_York", "marketState": "POST",
            "regularMarketPrice": {"raw": 29.27, "fmt": "29.27"},
            "regularMarketTime": {"raw": 1_781_121_600, "fmt": "4:00PM EDT"},
            **SMCI_PRE, **SMCI_POST,
        },
        now=_ny_datetime(2026, 6, 10, 17, 50),
        expected=dict(session="post", price=29.13, timestamp=1_781_128_103, market_state="POST",
                      regular_price=29.27, regular_timestamp=1_781_121_600),
    ),
    "page_regular_state_rejects_stale_extended_fields": dict(
        symbol="SMCI",
        page={"symbol": "SMCI", "marketState": "REGULAR", **SMCI_PRE},
        chart=_chart({"symbol": "SMCI", "marketState": "REGULAR"}, [1_781_100_000], [29.27]),
        now=_ny_datetime(2026, 6, 10, 14, 0),
        expected=None,
    ),
    "page_stale_state_uses_current_time": dict(
        symbol="SMCI",
        page={"symbol": "SMCI", "marketState": "REGULAR", "exchangeTimezoneName": "America/New_York",
              **SMCI_PRE, **SMCI_POST},
        now=_ny_datetime(2026, 6, 10, 17, 50),
        expected=dict(session="post", price=29.13, market_state="REGULAR"),
    ),
    "chart_latest_postmarket_candle": dict(
        symbol="nvda",
        chart=_chart({"symbol": "NVDA", "currency": "USD", "exchangeName": "NMS",
                      "exchangeTimezoneName": "America/New_York", "marketState": "POST",
                      "currentTradingPeriod": NVDA_REGULAR},
                     [1_776_782_700, 1_776_783_100, 1_776_783_160], [200.0, None, 205.5]),
        chart_url_parts=("https://query2.finance.yahoo.com/v8/finance/chart/NVDA?", "includePrePost=true"),
        expected=dict(symbol="NVDA", session="post", price=205.5),
    ),
    "chart_rejects_regular_session_candle": dict(
        symbol="NVDA",
        chart=_chart({"symbol": "NVDA", "currentTradingPeriod": NVDA_REGULAR}, [1_776_770_000], [200.0]),
        expected=None,
    ),
    "chart_rejects_closed_market_stale_postmarket_candle": dict(
        symbol="NVDA",
        chart=_chart({"symbol": "NVDA", "marketState": "CLOSED", "currentTradingPeriod": NVDA_REGULAR},
                     [1_776_783_160], [205.5]),
        expected=None,
    ),
    "chart_rejects_stale_candle_outside_current_periods": dict(
        symbol="SPY",
        chart=_chart({"symbol": "SPY", "currentTradingPeriod": SPY_PERIODS}, [1_780_703_999], [735.01]),
        expected=None,
    ),
    "chart_accepts_candle_inside_current_pre_period": dict(
        symbol="SPY",
        chart=_chart({"symbol": "SPY", "currentTradingPeriod": SPY_PERIODS}, [1_780_906_000], [736.25]),
        expected=dict(session="pre", price=736.25),
    ),
    "chart_accepts_prepre_state_without_regular_bounds": dict(
        symbol="NVDA",
        chart=_chart({"symbol": "NVDA", "marketState": "PREPRE", "exchangeTimezoneName": "America/New_York"},
                     [1_776_900_000], [207.25]),
        expected=dict(session="pre", price=207.25, market_state="PREPRE"),
    ),
}


class YahooFinanceClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_annual_performance_calculates_price_and_distributions(self) -> None:
        captured_urls: list[str] = []
        timestamps = [
            int(_ny_datetime(2019, 12, 31, 16, 0).timestamp()),
            int(_ny_datetime(2020, 1, 2, 16, 0).timestamp()),
            int(_ny_datetime(2020, 12, 31, 16, 0).timestamp()),
            int(_ny_datetime(2021, 12, 31, 16, 0).timestamp()),
            int(_ny_datetime(2022, 6, 10, 16, 0).timestamp()),
        ]
        result = _chart({"symbol": "^GSPC", "currency": "USD", "exchangeTimezoneName": "America/New_York"},
                        timestamps, [100.0, 101.0, 110.0, 99.0, 105.0])
        result["events"] = {"dividends": {
            "a": {"date": timestamps[1], "amount": 5.0},
            "b": {"date": timestamps[3], "amount": 7.0},
            "c": {"date": timestamps[4], "amount": 3.0},
        }}

        def fake_fetch(url: str) -> object:
            captured_urls.append(url)
            return {"chart": {"result": [result], "error": None}}

        client = YahooFinanceClient(fetch_json=fake_fetch, now=lambda: _ny_datetime(2022, 6, 14, 12, 0))
        performance = await client.get_annual_performance("SPX", start_year=2020)

        self.assertIn("/chart/%5EGSPC?", captured_urls[0])
        self.assertEqual(performance.requested_symbol, "SPX")
        self.assertEqual(performance.symbol, "^GSPC")
        self.assertEqual(len(performance.years), 3)
        self.assertAlmostEqual(performance.years[0].price_change_percent, 10.0)
        self.assertAlmostEqual(performance.years[0].distribution_percent_of_start, 5.0)
        self.assertAlmostEqual(performance.years[1].price_change_percent, -10.0)
        self.assertTrue(performance.years[2].partial_year)
        rendered = format_annual_performance(performance)
        self.assertIn("2020: price +10.00%", rendered)
        self.assertIn("Source: https://finance.yahoo.com/quote/^GSPC/history/", rendered)

    async def test_get_extended_hours_quote_session_selection(self) -> None:
        for name, case in EXTENDED_HOURS_CASES.items():
            with self.subTest(name):
                text_urls: list[str] = []
                chart_urls: list[str] = []

                def fetch_json(url: str, case=case, chart_urls=chart_urls) -> object:
                    chart_urls.append(url)
                    if case.get("chart") is None:
                        raise AssertionError("chart endpoint should not be called when page quote data is usable")
                    return {"chart": {"result": [case["chart"]], "error": None}}

                kwargs: dict[str, object] = {"fetch_json": fetch_json}
                if "page" in case:
                    page_text = _quote_page_html(case["page"]["symbol"], {"quoteResponse": {"result": [case["page"]]}})
                    kwargs["fetch_text"] = lambda url, page_text=page_text, text_urls=text_urls: (
                        text_urls.append(url) or page_text
                    )
                if "now" in case:
                    kwargs["now"] = lambda case=case: case["now"]
                client = YahooFinanceClient(**kwargs)

                if case["expected"] is None:
                    with self.assertRaises(YahooFinanceNoExtendedHoursError):
                        await client.get_extended_hours_quote(case["symbol"])
                    continue
                quote = await client.get_extended_hours_quote(case["symbol"])
                for field, value in case["expected"].items():
                    self.assertEqual(value, getattr(quote, field), field)
                if "text_urls" in case:
                    self.assertEqual(case["text_urls"], text_urls)
                for part in case.get("chart_url_parts", ()):
                    self.assertIn(part, chart_urls[0])

    async def test_get_market_snapshot_extracts_regular_session_valuation(self) -> None:
        captured_urls: list[str] = []
        body = {"quoteResponse": {"result": [{
            "symbol": "AAPL", "currency": "USD", "fullExchangeName": "NasdaqGS",
            "exchangeTimezoneName": "America/New_York", "marketState": "REGULAR",
            "regularMarketPrice": {"raw": 333.74}, "regularMarketTime": {"raw": 1_784_318_401},
            "marketCap": {"raw": 4_901_757_779_968}, "sharesOutstanding": {"raw": 14_687_356_000},
            "impliedSharesOutstanding": {"raw": 14_700_000_000},
        }]}}
        client = YahooFinanceClient(
            fetch_json=lambda url: {},
            fetch_text=lambda url: captured_urls.append(url) or _quote_page_html("AAPL", body),
            now=lambda: _ny_datetime(2026, 7, 17, 13, 0),
        )

        snapshot = await client.get_market_snapshot("aapl")

        self.assertEqual(captured_urls, ["https://finance.yahoo.com/quote/AAPL/"])
        self.assertEqual(snapshot.symbol, "AAPL")
        self.assertEqual(snapshot.market_cap, 4_901_757_779_968)
        self.assertEqual(snapshot.shares_outstanding, 14_687_356_000)
        self.assertEqual(snapshot.implied_shares_outstanding, 14_700_000_000)
        self.assertIsNone(snapshot.extended_price)


class YahooFinanceFormattingTests(unittest.TestCase):
    def test_format_yahoo_extended_hours_message(self) -> None:
        cases = {
            "post_includes_twelve_data_close_delta": (
                YahooExtendedHoursQuote(symbol="NVDA", price=205.5, timestamp=1_776_806_400, session="post",
                                        currency="USD", exchange_name="NMS", timezone_name="America/New_York",
                                        market_state="POST"),
                200.0,
                ("Yahoo Finance extended-hours fallback for: NVDA | NMS",
                 "After-hours price: USD 205.5000",
                 "Extended-hours change: +5.5000 (+2.75%) vs Twelve Data close 200.0000"),
            ),
            "labels_overnight": (
                YahooExtendedHoursQuote(symbol="SPY", price=737.76, timestamp=1_780_899_941, session="overnight",
                                        currency="USD", exchange_name="NYSEArca", timezone_name="America/New_York"),
                757.09,
                ("Overnight price: USD 737.7600",),
            ),
            "prefers_same_page_regular_close": (
                YahooExtendedHoursQuote(symbol="SPCX", price=166.8341, timestamp=1_781_308_799, session="post",
                                        currency="USD", exchange_name="NMS", timezone_name="America/New_York",
                                        regular_price=160.95, regular_previous_close=135.0, regular_change=25.95,
                                        regular_percent_change=19.22),
                152.96,
                ("Regular close (Yahoo): USD 160.9500 +25.9500 (+19.22%)",
                 "Extended-hours change: +5.8841 (+3.66%) vs Yahoo regular close 160.9500",
                 "Provider conflict: Twelve Data close 152.9600 differs from Yahoo regular close 160.9500"),
            ),
        }
        for name, (quote, regular_close, expected) in cases.items():
            with self.subTest(name):
                message = format_yahoo_extended_hours_message(quote, regular_close=regular_close)
                for fragment in expected:
                    self.assertIn(fragment, message)

    def test_format_yahoo_market_snapshot_exposes_compact_valuation_inputs(self) -> None:
        snapshot = YahooMarketSnapshot(
            symbol="AAPL",
            currency="USD",
            exchange_name="NasdaqGS",
            timezone_name="America/New_York",
            regular_timestamp=1_784_318_401,
            market_cap=4_901_757_779_968,
            shares_outstanding=14_687_356_000,
        )

        message = format_yahoo_market_snapshot_message(snapshot)

        self.assertIn("Yahoo Finance public-company valuation for: AAPL | NasdaqGS", message)
        self.assertIn("Market cap (regular-price basis): USD 4.9018T", message)
        self.assertIn("Shares outstanding: 14.6874B", message)
        self.assertIn("Valuation quote time:", message)


if __name__ == "__main__":
    unittest.main()
