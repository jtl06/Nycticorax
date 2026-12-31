import asyncio
from datetime import datetime, timedelta, timezone
import json
import time
import unittest
from unittest.mock import patch

import httpx

from nycti.chat.tool_fallback import looks_like_raw_tool_dump
from nycti.chat.tool_io import RequestScope, ToolStatus
from nycti.config import Settings
from nycti.runtime import build_application, open_runtime
from nycti.tavily.client import TAVILY_EXTRACT_URL, TAVILY_SEARCH_URL, TavilyClient
from nycti.web_search import EXA_SEARCH_URL
from tool_fakes import offline_executor


class SearchRoutingTests(unittest.IsolatedAsyncioTestCase):
    def client(self, handler):
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(http.aclose)
        return http

    async def test_shared_runtime_routes_discovery_to_exa_and_keeps_tavily_reads(self):
        settings = Settings.from_env(dict(DISCORD_TOKEN="test", OPENAI_API_KEY="test", EXA_API_KEY="example",
                                          TAVILY_API_KEY="fallback", DATABASE_URL="sqlite:///:memory:"))
        posts = []

        def respond(request):
            self.assertEqual(str(request.url), EXA_SEARCH_URL)
            self.assertEqual(request.headers["authorization"], "Bearer example")
            posts.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [
                {"url": "https://example.org/release", "title": "Report", "publishedDate": "2026-12-17",
                 "highlights": ["x" * 400, "Revenue outlook $68B", "y" * 350]},
                {"url": "https://example.org/exhibit", "text": "Filing, no title"},
            ]})

        def tavily_post(url, body):
            self.assertEqual(body["api_key"], "fallback")
            if url == TAVILY_EXTRACT_URL:
                return {"results": [{"url": body["urls"][0], "raw_content": "Page content"}]}
            self.assertEqual(url, TAVILY_SEARCH_URL)
            self.assertTrue(body["include_images"])
            return {"images": ["https://example.org/press.png"]}

        async with open_runtime(settings) as runtime:
            exa = runtime.exa_client
            agent, services = build_application(runtime)
            self.addAsyncCleanup(agent.close)
            tools = agent.tools.executor
            self.assertIs(services.actions.tavily, tools.tavily_client)
            self.assertIs(exa, tools.exa_client)
            self.assertIs(exa, tools.deep_research_service.exa_client)
            mock = self.client(respond)
            mock.headers.update(exa.headers)
            with (patch.object(exa, "post", mock.post),
                  patch.object(tools.tavily_client, "_post_json", tavily_post)):
                scope = RequestScope(user_id=1)
                result = await tools.execute(tool_name="web", arguments='{"query":"earnings"}', scope=scope)
                self.assertEqual(result.metrics["web_search_provider"], "exa")
                self.assertEqual(result.provenance, ("https://example.org/release", "https://example.org/exhibit"))
                self.assertIn("Published: 2026-12-17", result.content)
                self.assertIn("Revenue outlook $68B", result.content)
                self.assertEqual(600, len(next(s for s in result.content.splitlines() if "outlook" in s)))
                self.assertTrue(looks_like_raw_tool_dump(result.content))
                self.assertNotIn("Exa web results", result.fallback_reply)
                sources, _ = await tools.deep_research_service._search(0, "report", time.perf_counter() + 5)
                self.assertEqual(sources[0].url, result.provenance[0])
                for tool, args, expected in (
                    ("img_search", {"query": "logo"}, "press.png"),
                    ("url_extract", {"url": result.provenance[0]}, "Page content"),
                ):
                    response = await tools.execute(tool_name=tool, arguments=json.dumps(args), scope=scope)
                    self.assertIn(expected, response.content)
            self.assertEqual(posts, [
                dict(query="earnings", type="auto", numResults=5, contents={"highlights": True}),
                dict(query="report", type="auto", numResults=4, contents={"highlights": True}),
            ])
        self.assertTrue(exa.is_closed)

    async def test_mixed_batch_falls_back_only_for_unusable_results_and_reuses_success(self):
        calls, fallback = [], []

        def respond(request):
            body = json.loads(request.content)
            calls.append(body)
            match body["query"]:
                case "quota":
                    return httpx.Response(402, text="private response")
                case "empty":
                    return httpx.Response(200, json={"results": []})
                case "invalid":
                    return httpx.Response(200, json={"results": [None, {"title": "bad", "url": "file:///local",
                                                                       "highlights": ["not evidence"]}]})
                case _:
                    return httpx.Response(200, json={"results": [
                        {"title": "News", "url": "https://example.org/report", "highlights": ["Reported"]}]})

        def post(url, body):
            fallback.append(body)
            return {"results": [{"url": "https://example.org/other", "title": "Other", "content": "Backup"}]}

        tools = offline_executor(exa_client=self.client(respond), tavily_client=TavilyClient("dummy", post_json=post))
        scope = RequestScope(user_id=1)
        args = '{"queries":["good","quota","empty","invalid"],"topic":"finance","time_range":"week"}'
        for reuse in (0, 4):
            result = await tools.execute(tool_name="web", arguments=args, scope=scope)
            self.assertEqual(ToolStatus.OK, result.status)
            self.assertEqual(result.metrics["web_search_provider"], "exa,tavily")
            self.assertEqual(result.metrics["web_search_reused_count"], reuse)
            self.assertEqual(result.content.count("Tavily web results"), 3)
            self.assertNotIn("private response", result.content)
            self.assertNotIn("file:", result.content)
        self.assertEqual(4, len(calls))
        self.assertCountEqual(["quota", "empty", "invalid"], [b["query"] for b in fallback])
        for body in fallback:
            self.assertEqual(("basic", "finance", "week"), (body["search_depth"], body["topic"], body["time_range"]))
            self.assertNotIn("max_age_hours", body)
        for body in calls:
            self.assertIn("financial", body["objective"])
            since = datetime.fromisoformat(body["startPublishedDate"])
            self.assertAlmostEqual((datetime.now(timezone.utc) - since).total_seconds(), timedelta(days=7).total_seconds(), delta=5)

    async def test_timeout_uses_tavily_but_cancel_does_not(self):
        started = asyncio.Event()

        async def blocked(_):
            started.set()
            await asyncio.Future()

        fallback = TavilyClient("dummy", post_json=lambda *_: {"results": []})
        tools = offline_executor(exa_client=self.client(blocked), tavily_client=fallback)
        with patch.object(fallback, "search", wraps=fallback.search) as search:
            async def run():
                return await tools.execute(tool_name="web", arguments='{"query":"local","country":"china"}',
                                           scope=RequestScope(user_id=1))

            with patch("nycti.web_search.EXA_TIMEOUT_SECONDS", 0.02):
                self.assertEqual((await run()).status, ToolStatus.EMPTY)
            started.clear()
            job = asyncio.create_task(run())
            await asyncio.wait_for(started.wait(), timeout=1)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
            search.assert_awaited_once_with(query="local", max_results=5, country="china")

    async def test_exa_only_has_web_not_tavily_tools_and_does_not_leak_provider_errors(self):
        def respond(request):
            self.assertIn("china", json.loads(request.content)["objective"])
            return httpx.Response(200, text="malformed private response")

        tools = offline_executor(exa_client=self.client(respond), tavily_client=TavilyClient(None))
        scope = RequestScope(user_id=1)
        names = tools.available_tool_names(scope)
        self.assertIn("web", names)
        self.assertTrue(names.isdisjoint({"img_search", "earnings_card", "deep_research"}))
        result = await tools.execute(tool_name="web", arguments='{"query":"local","country":"china"}', scope=scope)
        self.assertEqual(result.status, ToolStatus.ERROR)
        self.assertNotIn("private response", result.content)
