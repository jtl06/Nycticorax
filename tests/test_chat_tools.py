import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from nycti.chat.action_confirmation import ActionConfirmationError
from nycti.chat.tools.content import (
    python,
    FINANCIAL_EXTRACT_FOCUS,
    default_extract_query,
    focused_extract_query,
)
from tool_fakes import offline_executor
from nycti.chat.tools.executor import ChatToolExecutor
from nycti.chat.tools.registry import TOOL_SPECS
from nycti.chat.tools.parsing import (
    PythonArguments,
    parse_annual_performance_arguments,
    parse_browser_extract_arguments,
    parse_channel_context_arguments,
    parse_create_reminder_arguments,
    parse_extract_url_arguments,
    parse_python_exec_arguments,
    parse_price_history_arguments,
    parse_send_channel_message_arguments,
    parse_tool_query_argument,
    parse_tool_query_list_arguments,
    parse_web_search_arguments,
    parse_tool_symbol_list_arguments,
    parse_youtube_transcript_arguments,
)
from nycti.chat.tools.schemas import (
    ANNUAL_PERFORMANCE_TOOL_NAME,
    BROWSER_EXTRACT_TOOL_NAME,
    CREATE_REMINDER_TOOL_NAME,
    DEEP_RESEARCH_TOOL_NAME,
    EXTRACT_URL_TOOL_NAME,
    GET_CHANNEL_CONTEXT_TOOL_NAME,
    IMAGE_SEARCH_TOOL_NAME,
    MEMORY_SEARCH_TOOL_NAME,
    PRICE_HISTORY_TOOL_NAME,
    PYTHON_EXEC_TOOL_NAME,
    REPORT_RESPONSE_ISSUE_TOOL_NAME,
    SEND_CHANNEL_MESSAGE_TOOL_NAME,
    STOCK_QUOTE_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
    YOUTUBE_TRANSCRIPT_TOOL_NAME,
    build_chat_tools,
)
from nycti.tavily.models import TavilySearchResponse, TavilySearchResult
from nycti.reminders.service import ReminderService


def _schema_names(tools: list[dict[str, object]]) -> list[str]:
    names: list[str] = []
    for tool in tools:
        function = tool.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if isinstance(name, str):
            names.append(name)
    return names


# (case name, parser, raw JSON, expected return value)
NORMALIZED_VALUE_CASES = (
    ("query_argument", parse_tool_query_argument, '{"query":"latest nvda earnings"}', "latest nvda earnings"),
    ("python_code", parse_python_exec_arguments, '{"code":"result = 2 + 2"}', "result = 2 + 2"),
    (
        "query_list_dedupes_case_insensitively",
        parse_tool_query_list_arguments,
        '{"queries":["NVDA earnings", "AMD earnings", "nvda earnings", "TSMC guidance", "AI capex"]}',
        ["NVDA earnings", "AMD earnings", "TSMC guidance", "AI capex"],
    ),
    (
        "query_list_single_query_compatibility",
        parse_tool_query_list_arguments,
        '{"query":"latest NVIDIA earnings"}',
        ["latest NVIDIA earnings"],
    ),
    ("symbols_comma_string", parse_tool_symbol_list_arguments, '{"symbol":"SPX, ES, NQ"}', ["SPX", "ES", "NQ"]),
    (
        "symbols_array_uppercases_and_dedupes",
        parse_tool_symbol_list_arguments,
        '{"symbols":["SPX", "es", "SPX", "NQ", "RTY", "YM", "CL", "GC", "SI", "HG", "ZB"]}',
        ["SPX", "ES", "NQ", "RTY", "YM", "CL", "GC", "SI", "HG", "ZB"],
    ),
    (
        "symbols_limited_to_ten",
        parse_tool_symbol_list_arguments,
        '{"symbols":["AAPL","MSFT","NVDA","AMZN","GOOG","META","TSLA","AVGO","BRK.B","JPM","LLY"]}',
        ["AAPL", "MSFT", "NVDA", "AMZN", "GOOG", "META", "TSLA", "AVGO", "BRK.B", "JPM"],
    ),
)

# (case name, parser, raw JSON, expected payload attributes)
TYPED_PAYLOAD_CASES = (
    (
        "reminder",
        parse_create_reminder_arguments,
        '{"message":"check NVDA","remind_at":"2026-03-22"}',
        {"message": "check NVDA", "remind_at": "2026-03-22"},
    ),
    (
        "annual_performance_uppercases_symbols",
        parse_annual_performance_arguments,
        '{"symbols":["jepi","spx"],"start_year":2020}',
        {"symbols": ("JEPI", "SPX"), "start_year": 2020},
    ),
    (
        "send_channel_message",
        parse_send_channel_message_arguments,
        '{"channel":"alerts","message":"deploy live"}',
        {"channel": "alerts", "message": "deploy live"},
    ),
    (
        "extract_url",
        parse_extract_url_arguments,
        '{"url":"https://example.com/post","query":"latest guidance"}',
        {"url": "https://example.com/post", "query": "latest guidance"},
    ),
    (
        "extract_url_null_query_is_omitted",
        parse_extract_url_arguments,
        '{"url":"https://example.com","query":null}',
        {"query": None},
    ),
    (
        "browser_extract_headed_flag",
        parse_browser_extract_arguments,
        '{"url":"https://example.com/post","query":"latest guidance","headed":true}',
        {"url": "https://example.com/post", "query": "latest guidance", "headed": True},
    ),
    (
        "youtube_transcript",
        parse_youtube_transcript_arguments,
        '{"url":"https://youtu.be/dQw4w9WgXcQ","query":"chorus"}',
        {"url": "https://youtu.be/dQw4w9WgXcQ", "query": "chorus"},
    ),
    (
        "web_search_freshness_controls",
        parse_web_search_arguments,
        '{"queries":["Palworld 1.0 status July 2026"],"topic":"news","time_range":"month","country":null}',
        {"queries": ("Palworld 1.0 status July 2026",), "topic": "news", "time_range": "month", "country": None},
    ),
    (
        "web_search_general_country_boost_lowercases",
        parse_web_search_arguments,
        '{"queries":["沈阳 暴雨 内涝"],"topic":"general","time_range":"week","country":"China"}',
        {"country": "china"},
    ),
    (
        "web_search_strict_nullable_options",
        parse_web_search_arguments,
        '{"queries":["Tesla market cap in 2020"],"topic":null,"time_range":null}',
        {"queries": ("Tesla market cap in 2020",), "topic": None, "time_range": None},
    ),
    (
        "price_history_optional_fields",
        parse_price_history_arguments,
        '{"symbol":"spy","mode":"extrema","interval":"1week","outputsize":8,'
        '"start_date":"2026-01-01","end_date":"2026-03-31"}',
        {
            "symbol": "SPY",
            "mode": "extrema",
            "interval": "1week",
            "outputsize": 8,
            "start_date": "2026-01-01",
            "end_date": "2026-03-31",
        },
    ),
    (
        "price_history_strict_nulls_use_defaults",
        parse_price_history_arguments,
        '{"symbol":"SPY","mode":null,"interval":null,"outputsize":null,"start_date":null,"end_date":null}',
        {"mode": "recent", "interval": "1day", "outputsize": 5, "start_date": None, "end_date": None},
    ),
    (
        "channel_context_defaults_multiplier",
        parse_channel_context_arguments,
        '{"mode":"summary"}',
        {"mode": "summary", "multiplier": 1, "expand": False},
    ),
    (
        "channel_context_expand",
        parse_channel_context_arguments,
        '{"mode":"raw","multiplier":2,"expand":true}',
        {"mode": "raw", "multiplier": 2, "expand": True},
    ),
)

# (case name, parser, raw JSON) that must parse to None
REJECTED_PAYLOAD_CASES = (
    ("reminder_missing_remind_at", parse_create_reminder_arguments, '{"message":"check NVDA"}'),
    ("reminder_null_message", parse_create_reminder_arguments, '{"message":null,"remind_at":"2026-03-22"}'),
    ("send_missing_message", parse_send_channel_message_arguments, '{"channel":"alerts"}'),
    ("extract_missing_url", parse_extract_url_arguments, '{"query":"latest guidance"}'),
    ("browser_missing_url", parse_browser_extract_arguments, '{"query":"missing url"}'),
    ("youtube_missing_url", parse_youtube_transcript_arguments, '{"query":"chorus"}'),
    ("web_unknown_time_range", parse_web_search_arguments, '{"query":"test","time_range":"decade"}'),
    ("web_country_with_news_topic", parse_web_search_arguments, '{"queries":["沈阳 暴雨"],"topic":"news","country":"china"}'),
    ("price_history_bad_outputsize", parse_price_history_arguments, '{"symbol":"SPY","outputsize":99}'),
    ("price_history_unknown_mode", parse_price_history_arguments, '{"symbol":"SPY","mode":"raw"}'),
    ("channel_context_unknown_mode", parse_channel_context_arguments, '{"mode":"all"}'),
    ("channel_context_multiplier_too_large", parse_channel_context_arguments, '{"mode":"raw","multiplier":4}'),
    ("channel_context_non_bool_expand", parse_channel_context_arguments, '{"mode":"raw","expand":"maybe"}'),
    ("python_missing_code", parse_python_exec_arguments, "{}"),
    ("python_blank_code", parse_python_exec_arguments, '{"code":"   "}'),
)


class ChatToolParsingTests(unittest.TestCase):
    def test_parsers_return_normalized_values(self) -> None:
        for name, parser, raw, expected in NORMALIZED_VALUE_CASES:
            with self.subTest(case=name):
                self.assertEqual(expected, parser(raw))

    def test_parsers_build_typed_payloads(self) -> None:
        for name, parser, raw, expected in TYPED_PAYLOAD_CASES:
            with self.subTest(case=name):
                payload = parser(raw)
                self.assertIsNotNone(payload)
                for field, value in expected.items():
                    self.assertEqual(value, getattr(payload, field), field)

    def test_parsers_reject_invalid_payloads(self) -> None:
        for name, parser, raw in REJECTED_PAYLOAD_CASES:
            with self.subTest(case=name):
                self.assertIsNone(parser(raw))

    def test_financial_url_gets_default_focused_extraction_query(self) -> None:
        self.assertEqual(
            FINANCIAL_EXTRACT_FOCUS,
            default_extract_query(
                "https://investor.nvidia.com/financial-info/quarterly-results/default.aspx"
            ),
        )
        self.assertIsNone(default_extract_query("https://example.com/blog/post"))
        focused = focused_extract_query(
            "https://ir.amd.com/news-events/press-releases/detail/1284/results",
            "revenue and EPS",
        )
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertTrue(focused.startswith("exact next-quarter revenue guidance"))
        self.assertIn("additional focus: revenue and EPS", focused)


_PROMOTION_ENABLED = {
    DEEP_RESEARCH_TOOL_NAME,
    PYTHON_EXEC_TOOL_NAME,
    STOCK_QUOTE_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
}

# (case name, enabled filter or None for all, promoted names, expected order)
SCHEMA_ORDER_CASES = (
    (
        "all_tools_default_order",
        None,
        (),
        [
            "watchlist",
            MEMORY_SEARCH_TOOL_NAME,
            WEB_SEARCH_TOOL_NAME,
            STOCK_QUOTE_TOOL_NAME,
            PRICE_HISTORY_TOOL_NAME,
            ANNUAL_PERFORMANCE_TOOL_NAME,
            GET_CHANNEL_CONTEXT_TOOL_NAME,
            IMAGE_SEARCH_TOOL_NAME,
            EXTRACT_URL_TOOL_NAME,
            BROWSER_EXTRACT_TOOL_NAME,
            YOUTUBE_TRANSCRIPT_TOOL_NAME,
            PYTHON_EXEC_TOOL_NAME,
            REPORT_RESPONSE_ISSUE_TOOL_NAME,
            CREATE_REMINDER_TOOL_NAME,
            SEND_CHANNEL_MESSAGE_TOOL_NAME,
            "market_report",
            DEEP_RESEARCH_TOOL_NAME,
        ],
    ),
    (
        "filter_exposed_tools",
        {PYTHON_EXEC_TOOL_NAME, WEB_SEARCH_TOOL_NAME},
        (),
        [WEB_SEARCH_TOOL_NAME, PYTHON_EXEC_TOOL_NAME],
    ),
    (
        "promotion_reorders_and_unpromoted_deep_is_last",
        _PROMOTION_ENABLED,
        (STOCK_QUOTE_TOOL_NAME,),
        [STOCK_QUOTE_TOOL_NAME, WEB_SEARCH_TOOL_NAME, PYTHON_EXEC_TOOL_NAME, DEEP_RESEARCH_TOOL_NAME],
    ),
    (
        "promoted_deep_leads",
        _PROMOTION_ENABLED,
        (DEEP_RESEARCH_TOOL_NAME, STOCK_QUOTE_TOOL_NAME),
        [DEEP_RESEARCH_TOOL_NAME, STOCK_QUOTE_TOOL_NAME, WEB_SEARCH_TOOL_NAME, PYTHON_EXEC_TOOL_NAME],
    ),
)

class ChatToolSchemaTests(unittest.TestCase):
    def test_build_chat_tools_filters_and_orders_tools(self) -> None:
        for name, enabled, promoted, expected in SCHEMA_ORDER_CASES:
            with self.subTest(case=name):
                if enabled is None:
                    tools = build_chat_tools()
                elif promoted:
                    tools = build_chat_tools(set(enabled), promoted_tool_names=promoted)
                else:
                    tools = build_chat_tools(set(enabled))
                names = _schema_names(tools)
                self.assertEqual(expected, names)
                if enabled is not None:
                    self.assertEqual(set(enabled), set(names))

    def test_registered_tool_contracts_are_strict_and_parseable(self) -> None:
        for tool in build_chat_tools():
            function = tool["function"]
            assert isinstance(function, dict)
            with self.subTest(tool=function["name"]):
                self.assertIs(function["strict"], True)
                parameters = function["parameters"]
                assert isinstance(parameters, dict)
                properties = parameters["properties"]
                assert isinstance(properties, dict)
                self.assertIs(parameters["additionalProperties"], False)
                self.assertEqual(set(parameters["required"]), set(properties))
        self.assertTrue(TOOL_SPECS)
        self.assertTrue(all(callable(spec.parse_arguments) for spec in TOOL_SPECS.values()))

    def test_tool_descriptions_explain_scope(self) -> None:
        for name, phrases in (
            (DEEP_RESEARCH_TOOL_NAME, ("slower than a direct lookup", "call the matching tools directly", "web evidence only")),
            (MEMORY_SEARCH_TOOL_NAME, ("Do not use memory as a fallback for public facts",)),
            (STOCK_QUOTE_TOOL_NAME, ("FX pairs", "market cap and shares outstanding")),
            (PRICE_HISTORY_TOOL_NAME, ("server pages through daily history",)),
        ):
            with self.subTest(tool=name):
                function = build_chat_tools({name})[0]["function"]
                for phrase in phrases:
                    self.assertIn(phrase, function["description"])

    def test_web_search_schema(self) -> None:
        props = build_chat_tools({WEB_SEARCH_TOOL_NAME})[0]["function"]["parameters"]["properties"]
        self.assertNotIn("query", props)
        self.assertEqual(props["queries"]["minItems"], 1)
        self.assertEqual(props["queries"]["maxItems"], 4)
        self.assertEqual(props["topic"]["enum"], ["general", "news", "finance", None])
        self.assertEqual(props["time_range"]["enum"], ["day", "week", "month", "year", None])
        self.assertIn("topic=general", props["country"]["description"])
        self.assertIn("requested local language", props["country"]["description"])

    def test_stock_schemas(self) -> None:
        quote = build_chat_tools({STOCK_QUOTE_TOOL_NAME})[0]["function"]["parameters"]
        self.assertEqual(set(quote["properties"]), {"symbols"})
        self.assertEqual(quote["required"], ["symbols"])
        description = quote["properties"]["symbols"]["description"]
        self.assertIn("market-cap comparison", description)
        self.assertIn("USD/JPY", description)
        history = build_chat_tools({PRICE_HISTORY_TOOL_NAME})[0]["function"]["parameters"]
        self.assertEqual(history["properties"]["mode"]["enum"], ["recent", "extrema", None])

    def test_research_schema(self) -> None:
        params = build_chat_tools({DEEP_RESEARCH_TOOL_NAME})[0]["function"]["parameters"]
        self.assertEqual(set(params["properties"]), {"question", "focus"})


class ChatToolExecutorPythonTests(unittest.IsolatedAsyncioTestCase):
    async def test_python_tool_respects_enabled_setting_for_non_admin(self) -> None:
        cases = (
            ("enabled", True, ("Python result", "result = 4"), None),
            ("disabled", False, (), "Python execution failed because PYTHON_TOOL_ENABLED is false."),
        )
        for name, enabled, fragments, exact in cases:
            with self.subTest(case=name):
                executor = offline_executor(
                    settings=SimpleNamespace(
                        python_tool_enabled=enabled,
                        python_tool_timeout_seconds=1.0,
                        python_tool_max_output_chars=1000,
                    ),
                )

                result = (await python(executor, PythonArguments(code="result = 2 + 2"), None)).content

                for fragment in fragments:
                    self.assertIn(fragment, result)
                if exact is not None:
                    self.assertEqual(exact, result)


_DEFAULT_SEND_ARGUMENTS = '{"channel":"123","message":"deploy live"}'


def _in_two_hours() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()


def _proposal_id(proposal: object) -> str:
    return proposal.content.split("`")[1]  # type: ignore[attr-defined]


# (case name, channel factory, send arguments, extra execute options, expected text, assert proposal metric)
SEND_PROPOSAL_REFUSAL_CASES = (
    (
        "current_channel_directs_normal_reply",
        lambda: _FakeSendChannel(guild_id=7),
        '{"channel":"99","message":"<@123> the build is ready"}',
        {},
        ("target is the current channel", "Reply directly in the current response"),
        True,
    ),
    (
        "channel_from_another_guild",
        lambda: _FakeSendChannel(guild_id=8),
        _DEFAULT_SEND_ARGUMENTS,
        {"run_id": "run-one", "step_index": 1},
        ("unknown, outside this server",),
        False,
    ),
    (
        "requester_lacks_permission",
        lambda: _FakeSendChannel(guild_id=7, requester_allowed=False, bot_allowed=True),
        _DEFAULT_SEND_ARGUMENTS,
        {},
        ("unavailable to the requester/bot",),
        False,
    ),
    (
        "bot_lacks_permission",
        lambda: _FakeSendChannel(guild_id=7, requester_allowed=True, bot_allowed=False),
        _DEFAULT_SEND_ARGUMENTS,
        {},
        ("unavailable to the requester/bot",),
        False,
    ),
    (
        "private_thread_requester_not_member",
        lambda: _FakeThreadChannel(guild_id=7, private=True, requester_member=False),
        _DEFAULT_SEND_ARGUMENTS,
        {},
        ("unavailable to the requester/bot",),
        False,
    ),
    (
        "locked_thread_without_manage_threads",
        lambda: _FakeThreadChannel(guild_id=7, private=False, locked=True, requester_manage_threads=False),
        _DEFAULT_SEND_ARGUMENTS,
        {},
        ("unavailable to the requester/bot",),
        False,
    ),
    (
        "archived_thread_without_manage_threads",
        lambda: _FakeThreadChannel(guild_id=7, private=False, archived=True, requester_manage_threads=False),
        _DEFAULT_SEND_ARGUMENTS,
        {},
        ("unavailable to the requester/bot",),
        False,
    ),
)


class ChatToolExecutorActionSafetyTests(unittest.IsolatedAsyncioTestCase):
    def _build_executor(
        self,
        channel: object,
        *,
        database: object | None = None,
        memory_service: object | None = None,
        reminder_service: object | None = None,
    ) -> ChatToolExecutor:
        return offline_executor(
            database=database or SimpleNamespace(),
            memory_service=memory_service or SimpleNamespace(),
            reminder_service=reminder_service or SimpleNamespace(),
            bot=SimpleNamespace(
                get_channel=lambda channel_id: channel,
                user=channel.guild.me,
            ),
        )

    def _build_reminder_executor(self, channel, reminder_service) -> ChatToolExecutor:  # type: ignore[no-untyped-def]
        return self._build_executor(
            channel,
            database=_FakeActionDatabase(),
            memory_service=_FakeActionMemoryService(),
            reminder_service=reminder_service,
        )

    async def _propose_send(self, executor, arguments=_DEFAULT_SEND_ARGUMENTS, **options):
        return await executor.execute(
            tool_name=SEND_CHANNEL_MESSAGE_TOOL_NAME,
            arguments=arguments,
            guild_id=7, channel_id=99, user_id=1, source_message_id=55, **options,
        )

    async def _propose_reminder(self, executor, remind_at):
        return await executor.execute(
            tool_name=CREATE_REMINDER_TOOL_NAME,
            arguments=f'{{"message":"check NVDA","remind_at":"{remind_at}"}}',
            guild_id=7, channel_id=99, user_id=1, source_message_id=55,
        )

    async def _confirm(self, executor, proposal_id, *, user_id=1):
        return await executor.actions.confirm_action(proposal_id, guild_id=7, channel_id=99, user_id=user_id)

    async def test_send_proposal_has_no_side_effect_and_only_bound_user_confirms_once(self) -> None:
        channel = _FakeSendChannel(guild_id=7)
        executor = self._build_executor(channel)

        proposal = await self._propose_send(executor, run_id="run-one", step_index=1)

        self.assertIn("Confirmation required", proposal.content)
        self.assertIn("Nothing has been executed", proposal.content)
        self.assertEqual(proposal.metrics["action_proposal_count"], 1)
        self.assertEqual(channel.messages, [])
        proposal_id = _proposal_id(proposal)

        with self.assertRaises(ActionConfirmationError):
            await self._confirm(executor, proposal_id, user_id=2)
        self.assertEqual(channel.messages, [])
        confirmed = await self._confirm(executor, proposal_id)

        self.assertIn("Sent confirmed message", confirmed)
        self.assertEqual(channel.messages, ["deploy live"])
        self.assertEqual(1, len(channel.send_kwargs))
        allowed_mentions = channel.send_kwargs[0].get("allowed_mentions")
        if allowed_mentions is not None:
            self.assertFalse(allowed_mentions.everyone)
            self.assertFalse(allowed_mentions.roles)
            self.assertFalse(allowed_mentions.users)
        with self.assertRaises(ActionConfirmationError):
            await self._confirm(executor, proposal_id)

    async def test_report_issue_marks_current_message_for_correction_learning(self) -> None:
        channel = _FakeSendChannel(guild_id=7)
        executor = self._build_executor(channel)
        executor.bot._response_diagnostic_cache = object()
        feedback_result = SimpleNamespace(logged=True, found=True)

        with patch(
            "nycti.feedback.record_response_feedback",
            new=AsyncMock(return_value=feedback_result),
        ):
            execution = await executor.execute(
                tool_name=REPORT_RESPONSE_ISSUE_TOOL_NAME,
                arguments='{"reason":"MemberA catchphrase was wrong"}',
                guild_id=7,
                channel_id=99,
                user_id=1,
                source_message_id=55,
            )

        self.assertEqual("ok", execution.status)
        self.assertEqual(1, execution.metrics["response_issue_log_count"])

    async def test_send_proposal_refusals_create_no_pending_action(self) -> None:
        for name, make_channel, arguments, options, fragments, check_metric in SEND_PROPOSAL_REFUSAL_CASES:
            with self.subTest(case=name):
                channel = make_channel()
                executor = self._build_executor(channel)

                execution = await self._propose_send(executor, arguments, **options)

                self.assertNotIn("Confirmation required", execution.content)
                for fragment in fragments:
                    self.assertIn(fragment, execution.content)
                if check_metric:
                    self.assertEqual(execution.metrics["action_proposal_count"], 0)
                self.assertEqual(0, await executor.actions.action_confirmations.pending_count())
                self.assertEqual([], channel.messages)

    async def test_revoked_permission_stops_confirmed_send(self) -> None:
        channel = _FakeSendChannel(guild_id=7)
        executor = self._build_executor(channel)
        proposal_id = _proposal_id(await self._propose_send(executor))
        channel.requester_allowed = False

        result = await self._confirm(executor, proposal_id)

        self.assertIn("can no longer view and send", result)
        self.assertEqual([], channel.messages)

    async def test_concurrent_confirmation_executes_once(self) -> None:
        for action in ("send", "reminder"):
            with self.subTest(action=action):
                channel = _FakeSendChannel(guild_id=7)
                reminder_service = _FakeReminderService()
                if action == "send":
                    executor = self._build_executor(channel)
                    proposal = await self._propose_send(executor)
                else:
                    executor = self._build_reminder_executor(channel, reminder_service)
                    proposal = await self._propose_reminder(executor, _in_two_hours())
                proposal_id = _proposal_id(proposal)

                results = await asyncio.gather(
                    *(self._confirm(executor, proposal_id) for _ in range(2)),
                    return_exceptions=True,
                )

                self.assertEqual(1, sum(isinstance(result, ActionConfirmationError) for result in results))
                if action == "send":
                    self.assertEqual(["deploy live"], channel.messages)
                else:
                    self.assertEqual(1, len(reminder_service.created))

    async def test_send_error_reports_unknown_and_retains_at_most_once_claim(self) -> None:
        channel = _FakeSendChannel(guild_id=7, send_error=RuntimeError("lost ack"))
        executor = self._build_executor(channel)
        proposal_id = _proposal_id(await self._propose_send(executor))

        result = await self._confirm(executor, proposal_id)

        self.assertIn("status", result)
        self.assertIn("unknown", result)
        self.assertIn(f"send_once:{proposal_id}", executor.actions._claimed_action_keys)

    async def test_reminder_proposal_has_no_side_effect_then_confirms_exactly_once(self) -> None:
        channel = _FakeSendChannel(guild_id=7)
        reminder_service = _FakeReminderService()
        executor = self._build_reminder_executor(channel, reminder_service)

        proposal = await self._propose_reminder(executor, _in_two_hours())

        self.assertIn("Action: create reminder", proposal.content)
        self.assertEqual([], reminder_service.created)
        proposal_id = _proposal_id(proposal)
        result = await self._confirm(executor, proposal_id)

        self.assertIn("Reminder `1` created", result)
        self.assertEqual(1, len(reminder_service.created))
        created = reminder_service.created[0]
        self.assertEqual("check NVDA", created["reminder_text"])
        self.assertEqual(7, created["guild_id"])
        self.assertEqual(99, created["channel_id"])
        self.assertEqual(1, created["user_id"])
        self.assertEqual(55, created["source_message_id"])
        with self.assertRaises(ActionConfirmationError):
            await self._confirm(executor, proposal_id)

    async def test_reminder_proposal_requires_requester_and_bot_permissions(self) -> None:
        for requester_allowed, bot_allowed in ((False, True), (True, False)):
            with self.subTest(requester_allowed=requester_allowed, bot_allowed=bot_allowed):
                channel = _FakeSendChannel(
                    guild_id=7,
                    requester_allowed=requester_allowed,
                    bot_allowed=bot_allowed,
                )
                reminder_service = _FakeReminderService()
                executor = self._build_reminder_executor(channel, reminder_service)

                execution = await self._propose_reminder(executor, _in_two_hours())

                self.assertIn("cannot view and send here", execution.content)
                self.assertEqual(0, await executor.actions.action_confirmations.pending_count())
                self.assertEqual([], reminder_service.created)

    async def test_reminder_revalidates_time_and_channel_permissions(self) -> None:
        for expired, revoke_permission in ((True, False), (False, True)):
            with self.subTest(expired=expired, revoke_permission=revoke_permission):
                channel = _FakeSendChannel(guild_id=7)
                reminder_service = _FakeReminderService()
                executor = self._build_reminder_executor(channel, reminder_service)
                proposal_id = _proposal_id(await self._propose_reminder(executor, _in_two_hours()))
                stored = executor.actions.action_confirmations._proposals[proposal_id]
                if expired:
                    executor.actions.action_confirmations._proposals[proposal_id] = replace(
                        stored,
                        payload=replace(
                            stored.payload,
                            remind_at_utc=datetime.now(timezone.utc) - timedelta(seconds=1),
                        ),
                    )
                if revoke_permission:
                    channel.requester_allowed = False

                result = await self._confirm(executor, proposal_id)

                expected = "already passed" if expired else "can no longer view and send"
                self.assertIn(expected, result)
                self.assertEqual([], reminder_service.created)


class _FakeGuild:
    def __init__(self, guild_id: int) -> None:
        self.id = guild_id
        self.requester = SimpleNamespace(id=1)
        self.me = SimpleNamespace(id=999)

    def get_member(self, user_id: int):  # type: ignore[no-untyped-def]
        if user_id == self.requester.id:
            return self.requester
        if user_id == self.me.id:
            return self.me
        return None


class _FakeSendChannel:
    def __init__(
        self,
        *,
        guild_id: int,
        requester_allowed: bool = True,
        bot_allowed: bool = True,
        send_error: Exception | None = None,
    ) -> None:
        self.guild = _FakeGuild(guild_id)
        self.requester_allowed = requester_allowed
        self.bot_allowed = bot_allowed
        self.send_error = send_error
        self.messages: list[str] = []
        self.send_kwargs: list[dict[str, object]] = []

    def permissions_for(self, member: object) -> object:
        allowed = (
            self.requester_allowed
            if getattr(member, "id", None) == self.guild.requester.id
            else self.bot_allowed
        )
        return SimpleNamespace(
            view_channel=allowed,
            send_messages=allowed,
            send_messages_in_threads=allowed,
        )

    async def send(self, message: str, **kwargs: object) -> object:
        self.messages.append(message)
        self.send_kwargs.append(kwargs)
        if self.send_error is not None:
            raise self.send_error
        message_id = len(self.messages)
        return SimpleNamespace(
            id=message_id,
            jump_url=f"https://discord.test/channels/{self.guild.id}/123/{message_id}",
        )


class _FakeThreadChannel(_FakeSendChannel):
    def __init__(
        self,
        *,
        guild_id: int,
        private: bool,
        locked: bool = False,
        archived: bool = False,
        requester_member: bool = True,
        requester_manage_threads: bool = False,
    ) -> None:
        super().__init__(guild_id=guild_id)
        self._private = private
        self.locked = locked
        self.archived = archived
        self.requester_manage_threads = requester_manage_threads
        self.members = [SimpleNamespace(id=self.guild.me.id)]
        if requester_member:
            self.members.append(SimpleNamespace(id=self.guild.requester.id))

    def is_private(self) -> bool:
        return self._private

    def permissions_for(self, member: object) -> object:
        base = super().permissions_for(member)
        return SimpleNamespace(
            view_channel=base.view_channel,
            send_messages=base.send_messages,
            send_messages_in_threads=base.send_messages_in_threads,
            manage_threads=(
                self.requester_manage_threads
                if getattr(member, "id", None) == self.guild.requester.id
                else True
            ),
        )

    async def fetch_member(self, user_id: int) -> object:
        for member in self.members:
            if member.id == user_id:
                return member
        raise LookupError("not a thread member")


class _FakeActionSession:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


class _FakeActionDatabase:
    def __init__(self) -> None:
        self.action_session = _FakeActionSession()

    @asynccontextmanager
    async def session(self):  # type: ignore[no-untyped-def]
        yield self.action_session


class _FakeActionMemoryService:
    async def get_timezone_name(self, _session: object, _user_id: int) -> str:
        return "UTC"


class _FakeReminderService:
    def __init__(self) -> None:
        self.created: list[dict[str, object]] = []

    @staticmethod
    def parse_remind_at(value: str, *, now: datetime):  # type: ignore[no-untyped-def]
        return ReminderService.parse_remind_at(value, now=now)

    async def create_reminder(self, _session: object, **values: object) -> object:
        self.created.append(values)
        return SimpleNamespace(id=len(self.created), **values)


class _FakeTavilyClient:
    def __init__(self, *, delay_seconds: float = 0.0) -> None:
        self.delay_seconds = delay_seconds
        self.calls: list[str] = []
        self.depths: list[str | None] = []
        self.topics: list[str | None] = []
        self.time_ranges: list[str | None] = []
        self.countries: list[str | None] = []
        self.search_depth = "ultra-fast"

    async def search(  # type: ignore[no-untyped-def]
        self,
        *,
        query: str,
        max_results: int,
        search_depth=None,
        topic=None,
        time_range=None,
        country=None,
    ):
        self.calls.append(query)
        self.depths.append(search_depth)
        self.topics.append(topic)
        self.time_ranges.append(time_range)
        self.countries.append(country)
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        return TavilySearchResponse(
            query=query,
            results=[
                TavilySearchResult(
                    title=f"Result for {query}",
                    url=f"https://example.com/{len(self.calls)}",
                    content=f"Evidence about {query}.",
                )
            ],
        )


_FRESH_FINANCE = {"depths": ["basic"], "topics": ["finance"], "time_ranges": ["week"]}

# (case name, arguments, expected recorded Tavily call attributes, expected execution metrics)
WEB_SEARCH_ROUTING_CASES = (
    (
        "ordinary_query_keeps_client_default_depth",
        '{"query":"best mechanical keyboard switches"}',
        {"depths": [None]},
        {},
    ),
    (
        "local_language_country_boost",
        '{"queries":["沈阳 暴雨 内涝"],"topic":"general","time_range":"week","country":"china"}',
        {"countries": ["china"], "topics": ["general"]},
        {"web_search_country": "china"},
    ),
    ("ticker_uses_fresh_finance", '{"query":"SPCX ticker SpaceX stock"}', _FRESH_FINANCE, {}),
    (
        "valuation_uses_fresh_finance",
        '{"query":"SpaceX and Tesla combined valuation market cap"}',
        _FRESH_FINANCE,
        {},
    ),
    (
        "historical_market_year_has_no_freshness",
        '{"queries":["Tesla market cap in 2020"],"topic":null,"time_range":null}',
        {"depths": ["basic"], "topics": ["finance"], "time_ranges": [None]},
        {},
    ),
    (
        "historical_intent_has_no_freshness",
        '{"queries":["historical SpaceX stock valuation"],"topic":null,"time_range":null}',
        {"topics": ["finance"], "time_ranges": [None]},
        {},
    ),
    (
        "relative_history_has_no_freshness",
        '{"queries":["Tesla stock valuation five years ago versus the past 3 years"],'
        '"topic":null,"time_range":null}',
        {"topics": ["finance"], "time_ranges": [None]},
        {},
    ),
    (
        "model_selected_freshness_is_honored",
        '{"query":"Palworld 1.0 status July 2026","topic":"news","time_range":"month"}',
        {"depths": ["basic"], "topics": ["news"], "time_ranges": ["month"]},
        {"web_search_topic": "news", "web_search_time_range": "month"},
    ),
)


class ChatToolExecutorWebSearchTests(unittest.IsolatedAsyncioTestCase):
    async def _search(self, executor, arguments):
        return await executor.execute(
            tool_name=WEB_SEARCH_TOOL_NAME, arguments=arguments,
            guild_id=None, channel_id=None, user_id=1, source_message_id=None,
        )

    def _build_executor(self, tavily_client: _FakeTavilyClient) -> ChatToolExecutor:
        return offline_executor(tavily_client=tavily_client)

    async def test_search_status_comes_from_provider_data_not_formatted_blocks(self):
        executor = self._build_executor(_FakeTavilyClient())
        with patch("nycti.chat.tools.content.format_tavily_search_message", return_value="Alternate layout"):
            result = await self._search(executor, '{"query":"test"}')
        self.assertEqual("ok", result.status)
        self.assertEqual("Alternate layout", result.content)

    async def test_execute_web_search_batches_queries_and_records_query_count(self) -> None:
        tavily_client = _FakeTavilyClient()
        executor = self._build_executor(tavily_client)

        execution = await self._search(executor, '{"queries":["NVDA earnings","AMD earnings","TSMC guidance"]}')

        self.assertEqual(tavily_client.calls, ["NVDA earnings", "AMD earnings", "TSMC guidance"])
        self.assertEqual(tavily_client.depths, ["basic", "basic", "basic"])
        self.assertEqual(execution.metrics["web_search_query_count"], 3)
        self.assertIn("Tavily web results for: NVDA earnings", execution.content)
        self.assertIn("Tavily web results for: AMD earnings", execution.content)

    async def test_execute_web_search_routes_depth_topic_freshness_and_country(self) -> None:
        for name, arguments, expected_calls, expected_metrics in WEB_SEARCH_ROUTING_CASES:
            with self.subTest(case=name):
                tavily_client = _FakeTavilyClient()
                executor = self._build_executor(tavily_client)

                execution = await self._search(executor, arguments)

                for attribute, expected in expected_calls.items():
                    self.assertEqual(expected, getattr(tavily_client, attribute), attribute)
                for metric, expected in expected_metrics.items():
                    self.assertEqual(expected, execution.metrics[metric], metric)

    async def test_execute_web_search_runs_batch_queries_concurrently(self) -> None:
        tavily_client = _FakeTavilyClient(delay_seconds=0.05)
        executor = self._build_executor(tavily_client)

        started_at = time.perf_counter()
        await self._search(executor, '{"queries":["one","two","three"]}')
        elapsed = time.perf_counter() - started_at

        self.assertLess(elapsed, 0.12)


if __name__ == "__main__":
    unittest.main()
