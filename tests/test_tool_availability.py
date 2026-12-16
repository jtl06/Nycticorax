from __future__ import annotations

from types import SimpleNamespace
import unittest

from tool_fakes import offline_executor
from nycti.chat.run_state import IsolatedUserData, RequestScope, ToolStatus
from nycti.chat.tools.executor import ChatToolExecutor

# Tools that need a server channel/request message; they vanish from user-only scopes.
CONTEXT_BOUND_TOOLS = {"channel_ctx", "reminder", "send_msg", "report_issue"}


class RuntimeToolAvailabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_dispatch_cannot_bypass_disabled_tools_or_missing_authority(self):
        executor = _executor()
        scope = RequestScope(user_id=1)
        for name, arguments in (
            ("web", '{"queries":["test"]}'), ("calc", '{"code":"print(1)"}'),
            ("watchlist", '{"action":"reset"}'), ("send_msg", '{"channel":"42","message":"hello"}'),
            ("reminder", '{"message":"hello","remind_at":"tomorrow"}'), ("report_issue", '{"reason":"wrong"}'),
        ):
            with self.subTest(name=name):
                self.assertNotIn(name, executor.available_tool_names(scope))
                response = await executor.execute(tool_name=name, arguments=arguments, scope=scope)
                self.assertEqual(response.status, ToolStatus.ERROR)
                self.assertIn("unavailable", response.content)
                self.assertIsNone(response.proposal)
                self.assertIsNone(scope.writes.latest)

    async def test_isolated_scope_never_falls_through_to_live_records(self):
        executor = _executor(market_key="configured")
        # No database/session exists. Neither a forced read nor an empty report can open one.
        scope = RequestScope(user_id=1, guild_id=2, channel_id=3, source_message_id=4, isolated=IsolatedUserData())
        names = executor.available_tool_names(scope)
        self.assertTrue({"memory_search", "watchlist", *CONTEXT_BOUND_TOOLS}.isdisjoint(names))
        for name in ("memory_search", "watchlist"):
            result = await executor.execute(tool_name=name, arguments="{}", scope=scope)
            self.assertEqual(ToolStatus.ERROR, result.status)
            self.assertIn("unavailable", result.content)
        result = await executor.execute(tool_name="market_report", arguments='{"symbols":[],"finish":true}', scope=scope)
        self.assertEqual(ToolStatus.EMPTY, result.status)
        self.assertIn("Which symbols", result.direct_reply)

    def test_unconfigured_providers_are_not_exposed(self) -> None:
        names = _executor().available_tool_names(RequestScope(user_id=1, guild_id=1, channel_id=2, source_message_id=3))

        # Public market pages require no API key, so url_extract stays available.
        self.assertLessEqual({*CONTEXT_BOUND_TOOLS, "memory_search", "url_extract"}, names)
        self.assertTrue({
            "web", "img_search", "yt_transcript", "quote", "price_hist", "calc", "deep_research",
        }.isdisjoint(names))
        self.assertNotIn("browser_extract", names)

    def test_yahoo_alone_supports_research_quotes_and_reports(self) -> None:
        executor = _executor()
        executor.yahoo_finance_client = SimpleNamespace()
        names = executor.available_tool_names(RequestScope(user_id=1))
        self.assertLessEqual({"quote", "price_hist", "market_report", "annual_perf"}, names)

    def test_request_context_removes_only_context_bound_tools(self) -> None:
        names = _executor(tavily_key="key", market_key="key", python_enabled=True).available_tool_names(
            RequestScope(user_id=1)
        )

        self.assertTrue(CONTEXT_BOUND_TOOLS.isdisjoint(names))
        self.assertLessEqual({"web", "quote", "calc"}, names)


def _executor(
    *, tavily_key: str | None = None, market_key: str | None = None, python_enabled: bool = False,
) -> ChatToolExecutor:
    return offline_executor(
        settings=SimpleNamespace(python_tool_enabled=python_enabled),
        market_data_client=SimpleNamespace(api_key=market_key),
        tavily_client=SimpleNamespace(api_key=tavily_key),
    )


if __name__ == "__main__":
    unittest.main()
