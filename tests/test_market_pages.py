import asyncio
import json
from types import SimpleNamespace
import unittest

from nycti.chat.tools.content import url_extract, default_extract_query
from nycti.chat.tools.market_pages import market_page_info
from nycti.chat.tools.market_page_data import MarketPageObservation
from nycti.chat.tools.parsing import UrlExtractToolArguments, parse_extract_url_arguments
from nycti.tavily.models import TavilyExtractResponse, TavilyExtractResult


class MarketPageTests(unittest.TestCase):
    def test_direct_success_and_validation_fallback(self):
        async def run():
            url = "https://stockanalysis.com/stocks/mu/"
            calls = []

            async def extract(**kwargs):
                calls.append(kwargs)
                return TavilyExtractResponse(url, [TavilyExtractResult(url, "Fallback evidence")])

            async def direct(_):
                return MarketPageObservation(url, "MU", "2026-10-30T00:00:00+00:00")

            tool = SimpleNamespace()
            tool.tavily_client = SimpleNamespace(extract=extract)
            tool.market_page_client = SimpleNamespace(get=direct)
            self.assertTrue((await url_extract(tool, UrlExtractToolArguments(url=url, query=None), None)).content.startswith("Direct market page"))
            self.assertEqual([], calls)

            async def broken(_):
                raise ValueError("layout changed")

            tool.market_page_client = SimpleNamespace(get=broken)
            self.assertIn("Fallback evidence", (await url_extract(tool, UrlExtractToolArguments(url=url, query=None), None)).content)
            self.assertEqual(1, len(calls))
        asyncio.run(run())

    def test_symbol_lookup_routes_or_rejects_ambiguous_inputs(self):
        # (arguments, resolved URL or None when the lookup must be rejected)
        cases = (
            ({"market_source": "stockscan", "symbol": "nvda"}, "https://stockscan.io/stocks/NVDA/price-history"),
            ({"market_source": "stockanalysis", "symbol": "MU", "url": None}, "https://stockanalysis.com/stocks/mu/"),
            ({"url": "https://stockanalysis.com/etf/spy/", "market_source": None, "symbol": None},
             "https://stockanalysis.com/etf/spy/"),
            ({"market_source": "unknown", "symbol": "NVDA"}, None),
            ({"market_source": "stockscan", "symbol": "../NVDA"}, None),
            ({"market_source": "stockscan", "symbol": "NVDA?x=1"}, None),
            ({"market_source": "stockanalysis", "symbol": "NVDA", "url": "https://example.com"}, None),
            ({"market_source": "stockanalysis", "symbol": 12}, None),
            ({"symbol": "NVDA"}, None),
            ({"market_source": "stockscan"}, None),
            ({"market_source": "stockanalysis", "symbol": "BRK.B"}, None),
        )
        for arguments, url in cases:
            with self.subTest(arguments=arguments):
                result = parse_extract_url_arguments(json.dumps(arguments))
                if url is None:
                    self.assertIsNone(result)
                else:
                    self.assertIsNotNone(result)
                    self.assertEqual(url, result.url)

    def test_focus_is_scoped_to_real_source_routes(self):
        for url in ("https://stockscan.io/stocks/NVDA/price-history",
                    "https://stockanalysis.com/stocks/mu/", "https://stockanalysis.com/etf/spy/"):
            with self.subTest(url=url):
                self.assertIsNotNone(default_extract_query(url))
        for url in ("https://stockanalysis.com.evil.invalid/stocks/mu/",
                    "https://stockanalysis.com@evil.invalid/stocks/mu/",
                    "https://stockanalysis.com:bad/stocks/mu/", "https://stockanalysis.com/p/private",
                    "https://stockscan.io/stocks/NVDA/forecast"):
            with self.subTest(url=url):
                self.assertIsNone(market_page_info(url))

    def test_extraction_preserves_basis_and_timestamp_without_becoming_quote_feed(self):
        async def run():
            for source, symbol, evidence, expected_focus, expected_note in (
                ("stockscan", "NVDA", "Split/dividend-adjusted ATH $150 on June 1; coverage begins 2016.",
                 "adjustment basis", "not a complete candle series"),
                ("stockanalysis", "MU", "Regular close $100; AH $102 at 6:05 PM ET, +2% vs close.",
                 "percentage-change comparison basis", "not a streaming feed"),
            ):
                payload = parse_extract_url_arguments(json.dumps({"market_source": source, "symbol": symbol}))
                calls = []

                async def extract(**kwargs):
                    calls.append(kwargs)
                    return TavilyExtractResponse(payload.url, [TavilyExtractResult(payload.url, evidence)])

                tool = SimpleNamespace()
                tool.tavily_client = SimpleNamespace(extract=extract)
                result = await url_extract(tool, UrlExtractToolArguments(url=payload.url, query="requested detail"), None)
                self.assertEqual(1, len(calls))
                self.assertEqual(payload.url, calls[0]["url"])
                self.assertEqual(5, calls[0]["chunks_per_source"])
                self.assertIn(expected_focus, calls[0]["query"])
                self.assertIn("requested detail", calls[0]["query"])
                self.assertIn(evidence, result.content)
                self.assertIn(expected_note, result.content)
                self.assertTrue(result.content.startswith("Tavily extract for:"))
        asyncio.run(run())

    def test_empty_page_is_not_reported_as_usable_market_evidence(self):
        async def extract(**kwargs):
            return TavilyExtractResponse(kwargs["url"], [])

        tool = SimpleNamespace()
        tool.tavily_client = SimpleNamespace(extract=extract)
        result = asyncio.run(url_extract(tool, UrlExtractToolArguments(url="https://stockanalysis.com/stocks/mu/", query=None), None))
        self.assertEqual("empty", result.status)
        self.assertTrue(result.content.startswith("No extractable content"))
        self.assertNotIn("Market-page interpretation", result.content)


if __name__ == "__main__":
    unittest.main()
