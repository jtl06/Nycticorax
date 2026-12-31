import unittest
from unittest.mock import patch
from urllib.error import URLError

from nycti.tavily.client import TAVILY_EXTRACT_URL, TAVILY_SEARCH_URL, TavilyClient
from nycti.tavily.formatting import (
    format_tavily_extract_message,
    format_tavily_image_search_message,
    format_search_message,
)
from nycti.tavily.models import (
    TavilyAPIKeyMissingError,
    TavilyExtractResponse,
    TavilyExtractResult,
    TavilyHTTPError,
    TavilySearchResponse,
    TavilySearchResult,
)

_KEY = "tvly-test-key"
_ARTICLE = "https://example.com/article"
_TANK_IMAGES = ["https://example.com/cartier-tank-1.jpg", "https://example.com/cartier-tank-2.jpg"]


class TavilyFormattingTests(unittest.TestCase):
    def test_search_preserves_the_complete_discovery_link_only(self):
        def snippet(content):
            hit = TavilySearchResult("Archive", _ARTICLE, content)
            return format_search_message(TavilySearchResponse("release", [hit])).splitlines()[-1]

        url = "https://example.com/news/" + "long-title-" * 51 + "current-report?id=312"
        linked = f"[New quarterly release]({url})"
        self.assertEqual(linked, snippet(linked))
        self.assertEqual(linked + " ...", snippet(linked + " unrelated stale text" * 200))
        self.assertIn(url, snippet("Notice: " + url + " more"))
        boundary = "https://example.com/filing".ljust(597, "a")
        self.assertEqual(boundary + " ...", snippet(boundary + " stale excerpt"))
        self.assertEqual("x" * 600, snippet("x" * 600))
        self.assertEqual("x" * 597 + "...", snippet("x" * 900))
        for target in ("https://example.com/broken-...", "https://example.com/" + "x" * 900):
            self.assertNotIn("https://", snippet("[New notice](" + target + ")"))
        self.assertNotIn("https://", snippet("[New notice](https://example.com/broken"))

    def test_format_messages(self) -> None:
        cases = (
            (
                "empty search",
                format_search_message,
                TavilySearchResponse(query="test", results=[]),
                ("No web results found",),
            ),
            (
                "search title url snippet",
                format_search_message,
                TavilySearchResponse(
                    query="apple earnings",
                    results=[
                        TavilySearchResult(
                            title="Apple Investor Relations",
                            url="https://investor.apple.com",
                            content="Apple reported quarterly earnings and provided guidance.",
                            published_date="2026-07-09",
                        )
                    ],
                ),
                (
                    "Tavily web results for: apple earnings",
                    "Apple Investor Relations",
                    "https://investor.apple.com",
                    "Published: 2026-07-09",
                ),
            ),
            (
                "extract url title content",
                format_tavily_extract_message,
                TavilyExtractResponse(
                    url="https://example.com/post",
                    query="expense guidance",
                    results=[
                        TavilyExtractResult(
                            url="https://example.com/post",
                            title="Investor update",
                            raw_content="Micron guided operating expenses higher next quarter.",
                        )
                    ],
                ),
                (
                    "Tavily extract for: https://example.com/post",
                    "Title: Investor update",
                    "Focus: expense guidance",
                    "Micron guided operating expenses",
                ),
            ),
            (
                "image search direct urls",
                format_tavily_image_search_message,
                TavilySearchResponse(query="cartier tank watch", results=[], images=list(_TANK_IMAGES)),
                ("Tavily image results for: cartier tank watch", _TANK_IMAGES[0]),
            ),
        )
        for name, formatter, response, expected in cases:
            with self.subTest(name):
                message = formatter(response)
                for fragment in expected:
                    self.assertIn(fragment, message)


class TavilyClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_payloads_and_parsed_responses(self) -> None:
        empty = {"results": []}
        cases = (
            # name, client kwargs, method, args, call kwargs, fake response, endpoint, payload subset
            (
                "search structured results", {}, "search", ("latest msft earnings",), {"max_results": 3},
                {"results": [{
                    "title": "Q4 earnings release",
                    "url": "https://example.com/earnings",
                    "content": "Quarterly earnings summary",
                    "score": 0.93,
                    "published_date": "2026-07-09",
                }]},
                TAVILY_SEARCH_URL,
                {"api_key": _KEY, "search_depth": "basic", "max_results": 3, "include_images": False},
            ),
            (
                "configured search depth", {"search_depth": "fast"}, "search",
                ("latest msft earnings",), {}, empty, TAVILY_SEARCH_URL, {"search_depth": "fast"},
            ),
            (
                "per-call search depth override", {"search_depth": "ultra-fast"}, "search",
                ("latest msft earnings",), {"search_depth": "basic"}, empty, TAVILY_SEARCH_URL,
                {"search_depth": "basic"},
            ),
            (
                "finance topic and time range", {}, "search", ("SPCX ticker",),
                {"search_depth": "basic", "topic": "finance", "time_range": "week"}, empty, TAVILY_SEARCH_URL,
                {"search_depth": "basic", "topic": "finance", "time_range": "week"},
            ),
            (
                "country for general topic", {}, "search", ("沈阳 暴雨 内涝",),
                {"search_depth": "basic", "topic": "general", "country": "China"}, empty, TAVILY_SEARCH_URL,
                {"topic": "general", "country": "china"},
            ),
            (
                "image search", {}, "image_search", ("cartier tank watch",), {"max_results": 2},
                {"results": [], "images": [_TANK_IMAGES[0], {"url": _TANK_IMAGES[1]}]},
                TAVILY_SEARCH_URL, {"include_images": True},
            ),
            (
                "extract structured results", {}, "extract", (_ARTICLE,), {"query": "main points"},
                {"results": [{
                    "url": _ARTICLE,
                    "title": "Example article",
                    "raw_content": "This page contains the extracted body content.",
                }]},
                TAVILY_EXTRACT_URL,
                {"api_key": _KEY, "urls": [_ARTICLE], "query": "main points", "chunks_per_source": 3},
            ),
            (
                "extract five focused chunks", {}, "extract", (_ARTICLE,),
                {"query": "revenue guidance", "chunks_per_source": 5}, empty, TAVILY_EXTRACT_URL,
                {"chunks_per_source": 5},
            ),
        )
        for name, client_kwargs, method, args, call_kwargs, fake_response, endpoint, expected in cases:
            with self.subTest(name):
                captured: list[tuple[str, object]] = []

                def fake_post(url: str, payload: object, _response: object = fake_response) -> object:
                    captured.append((url, payload))
                    return _response

                client = TavilyClient(_KEY, post_json=fake_post, **client_kwargs)
                response = await getattr(client, method)(*args, **call_kwargs)

                self.assertEqual(endpoint, captured[0][0])
                payload = captured[0][1]
                assert isinstance(payload, dict)
                for key, value in expected.items():
                    self.assertEqual(value, payload[key], key)
                self._assert_parsed(method, fake_response, response)

    def _assert_parsed(self, method: str, fixture: dict, response: object) -> None:
        if not fixture.get("results") and not fixture.get("images"):
            self.assertFalse(response.results)
            return
        if method == "search":
            assert isinstance(response, TavilySearchResponse)
            self.assertEqual("latest msft earnings", response.query)
            self.assertEqual(1, len(response.results))
            self.assertEqual("Q4 earnings release", response.results[0].title)
            self.assertEqual("2026-07-09", response.results[0].published_date)
        elif method == "image_search":
            assert isinstance(response, TavilySearchResponse)
            self.assertEqual("cartier tank watch", response.query)
            self.assertEqual(_TANK_IMAGES, response.images)
        elif method == "extract":
            assert isinstance(response, TavilyExtractResponse)
            self.assertEqual(_ARTICLE, response.url)
            self.assertEqual("main points", response.query)
            self.assertEqual(1, len(response.results))
            self.assertEqual("Example article", response.results[0].title)
        else:
            self.fail(f"Missing response check for {method}")

    def test_invalid_search_depth_raises(self) -> None:
        with self.assertRaises(ValueError):
            TavilyClient(_KEY, search_depth="turbo")

    async def test_missing_api_key_fails_fast(self) -> None:
        called = False

        def fake_post(url: str, payload: object) -> object:
            nonlocal called
            called = True
            return {}

        client = TavilyClient(None, post_json=fake_post)
        with self.assertRaises(TavilyAPIKeyMissingError):
            await client.search("test")
        self.assertFalse(called)

    def test_post_json_sync_wraps_url_errors(self) -> None:
        client = TavilyClient(_KEY)
        with patch("nycti.tavily.client.urlopen", side_effect=URLError("boom")):
            with self.assertRaises(TavilyHTTPError):
                client._post_json_sync("https://example.com", {"query": "test"})


if __name__ == "__main__":
    unittest.main()
