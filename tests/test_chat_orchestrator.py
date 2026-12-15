from __future__ import annotations

import asyncio
import json
from operator import attrgetter
import time
from types import SimpleNamespace
import unittest

from nycti.chat.evidence import build_evidence_ledger
from nycti.chat.loop_messages import fallback_text
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.orchestrator_support import looks_structurally_incomplete_answer
from nycti.chat.run_state import (
    AgentBudget,
    AgentRun,
    AnswerProfile,
    CorrectionKind, EvidenceMode,
    StopReason,
    ToolOutcome,
    ToolStatus,
)
from nycti.chat.tool_fallback import fallback_tool_result
from nycti.chat.tool_eligibility import (
    READ_ONLY_TOOL_NAMES,
    select_answer_plan,
    select_eligible_tools,
)
from nycti.chat.tool_runner import ToolRunner


class ToolFallbackTests(unittest.TestCase):
    def test_research_packet_never_becomes_discord_fallback(self) -> None:
        from nycti.chat.orchestrator_support import looks_like_raw_tool_dump

        packet = "Web research evidence follows.\n\nDeep research evidence for: market drop\n" + "Excerpt: unverified\n" * 400
        echo = "Here's what I found:\n" + packet
        self.assertTrue(looks_like_raw_tool_dump(echo))
        for mode in (EvidenceMode.INTERNAL, EvidenceMode.CITED):
            run = AgentRun(messages=[], evidence_mode=mode)
            run.outcomes.append(ToolOutcome(call_id="a", tool_name="deep_research",
                arguments="{}", status=ToolStatus.OK, content="New header\n" + "unverified " * 800))
            for answer in (fallback_text(run), fallback_text(run, echo)):
                self.assertIn("couldn't finish checking", answer)
                self.assertLess(len(answer), 150)
                self.assertNotIn("unverified", answer)

    def test_fallback_tool_result_sanitizes_raw_dumps(self) -> None:
        tavily = "Tavily web results for: nvda earnings\n\n1. Headline\nhttps://example.com\nsnippet"
        memory_stock = (
            "Tavily web results for: Samsung Electronics stock drop January 2025 earnings results\n\n"
            "1. Chip Stocks Tumble Again, Jobs Cool and Rivian Rallies - WSJ\n"
            "https://www.wsj.com/finance/investing/chip-stocks-tumble-again-fb8cb62e\n"
            "Memory stocks were particularly hard hit, with Sandisk falling 14.1% and Samsung "
            "Electronics declining 9.1% overnight. Other big tech companies fell as well."
        )
        dump_markers = ("Tavily web results for:", "Unsynthesized snippets")
        # (name, raw tool output, include_sources, required phrases, forbidden phrases)
        cases = (
            ("channel_context_not_dumped",
             "Older Discord channel context (raw, oldest to newest):\n"
             "[2026-04-13 04:00 UTC] MemberC: one\n"
             "[2026-04-13 04:01 UTC] MemberA: two",
             False, ("couldn't produce a clean final reply",), ("MemberC: one",)),
            ("tavily_dump_sanitized", tavily, False,
             ("couldn't finish the normal synthesis", "Headline: snippet"),
             ("https://example.com", *dump_markers)),
            ("tavily_dump_cited_keeps_source_link", tavily, True, ("[Headline](https://example.com)",), ()),
            ("memory_stock_answers_from_source_signal", memory_stock, False,
             ("Memory stocks were particularly hard hit",), ("wsj.com", *dump_markers)),
        )
        for name, raw, include_sources, present, absent in cases:
            with self.subTest(name):
                result = (
                    fallback_tool_result(raw, include_sources=True) if include_sources
                    else fallback_tool_result(raw)
                )
                for phrase in present:
                    self.assertIn(phrase, result)
                for phrase in absent:
                    self.assertNotIn(phrase, result)

    def test_custom_emoji_suffix_is_not_an_incomplete_colon(self) -> None:
        self.assertFalse(
            looks_structurally_incomplete_answer("That account is running on vibes. :kekw:")
        )
        self.assertFalse(
            looks_structurally_incomplete_answer(
                "That account is running on vibes. <:kekw:1234567890>"
            )
        )
        self.assertTrue(looks_structurally_incomplete_answer("Here are the reasons:"))

    def test_run_fallback_prefers_structured_quote_over_later_web_dump(self) -> None:
        run = AgentRun(messages=[])
        run.outcomes.extend(
            [
                ToolOutcome(
                    call_id="quote-1",
                    tool_name="quote",
                    arguments='{"symbols":["NVDA","AMD"]}',
                    status=ToolStatus.OK,
                    content="Twelve Data market quote for: NVIDIA Corporation (NVDA)\nLast price: USD 221.1900",
                    metrics={"stock_quote_success_symbol_count": 2},
                ),
                ToolOutcome(
                    call_id="web-1",
                    tool_name="web",
                    arguments='{"queries":["market report"]}',
                    status=ToolStatus.OK,
                    content=(
                        "Tavily web results for: market report\n\n"
                        "1. Irrelevant late result\nhttps://example.com\nA broad snippet."
                    ),
                ),
            ]
        )

        answer = fallback_text(run)

        self.assertIn("couldn't finish the requested analysis", answer)
        self.assertNotIn("market quote for:", answer)
        self.assertNotIn("Irrelevant late result", answer)


class AgentRunTests(unittest.TestCase):
    GUILD_TOOL_NAMES = READ_ONLY_TOOL_NAMES | {"reminder", "report_issue", "send_msg", "watchlist"}

    def test_answer_plan_selection_cases(self) -> None:
        guild_tools = self.GUILD_TOOL_NAMES
        grounded_default = {"profile": AnswerProfile.GROUNDED, "reasoning_effort_override": None}
        # (name, request, extra select_answer_plan kwargs, expected plan fields by attribute path)
        cases = (
            *(
                (f"unprefixed_default:{prompt}", prompt, {}, grounded_default)
                for prompt in ("Tell me a joke", "What is the latest release?", "Do rigorous research", "NVDA quote")
            ),
            ("comparison_stays_grounded_without_explicit_deep",
             "Compare the latest NVIDIA and AMD earnings and verify the guidance with source links.", {},
             {**grounded_default, "eligible_tool_names": guild_tools,
              "budget.total_timeout_seconds": AgentBudget().total_timeout_seconds}),
            ("colon_depth_shorthand_promotes_meta_tool", "Deep: compare the supplied evidence", {},
             {"profile": AnswerProfile.DEEP, "explicit_override": True,
              "promoted_tool_names[0]": "deep_research"}),
            ("simple_current_comparison_stays_grounded", "Compare the current prices of AAPL and MSFT.", {},
             grounded_default),
            ("explicit_depth_changes_budget_not_proposal_reachability",
             "depth: quick remind me tomorrow to file the report", {},
             {"profile": AnswerProfile.QUICK, "explicit_override": True, "eligible_tool_names": guild_tools}),
            ("explicit_auto_uses_conservative_detection", "/depth auto tell me a joke", {},
             {"profile": AnswerProfile.GROUNDED, "explicit_override": True, "selection_reason": "default"}),
            ("textual_depth_override_wins_over_runtime_preference", "depth: quick tell me a joke",
             {"depth_override": AnswerProfile.DEEP},
             {"profile": AnswerProfile.QUICK, "explicit_override": True}),
            ("annual_dividend_comparison_keeps_all_tools_unpromoted",
             "Give me dividend and underlying change percentage by year for JEPI. Compare it with SPX.", {},
             {"eligible_tool_names": guild_tools, "promoted_tool_names": ()}),
        )
        for name, request, kwargs, expected in cases:
            with self.subTest(name):
                plan, _ = select_answer_plan(request_text=request, guild_id=1, **kwargs)
                for path, value in expected.items():
                    actual = _plan_value(plan, path)
                    if value is True:
                        self.assertTrue(actual, path)
                    elif value is None:
                        self.assertIsNone(actual, path)
                    else:
                        self.assertEqual(value, actual, path)

    def test_state_and_budget_are_typed(self) -> None:
        run = AgentRun(messages=[], budget=AgentBudget(max_model_turns=2, max_tool_calls=1))
        self.assertTrue(run.can_start_model_turn())
        self.assertEqual(1, run.remaining_tool_calls())
        run.stop_reason = StopReason.FINAL_TEXT
        self.assertEqual("final_text", run.stop_reason)

    def test_corrections_are_one_shot_per_category_and_globally_bounded(self) -> None:
        run = AgentRun(messages=[], budget=AgentBudget(max_corrections=2))

        self.assertTrue(run.use_correction(CorrectionKind.DUPLICATE_TOOL))
        self.assertFalse(run.use_correction(CorrectionKind.DUPLICATE_TOOL))
        self.assertTrue(run.use_correction(CorrectionKind.ANSWER_REPAIR))
        self.assertFalse(run.use_correction(CorrectionKind.EMPTY_TURN))
        self.assertEqual(2, run.corrections)
        self.assertEqual(
            {CorrectionKind.DUPLICATE_TOOL, CorrectionKind.ANSWER_REPAIR},
            run.correction_kinds,
        )

    def test_action_proposal_tools_do_not_derive_authority_from_request_text(self) -> None:
        ordinary, _ = select_eligible_tools(
            request_text="What is NVIDIA trading at?",
            guild_id=1,
        )
        reminder, _ = select_eligible_tools(
            request_text="Remind me tomorrow to send the report",
            guild_id=1,
        )
        direct_message, _ = select_eligible_tools(
            request_text="Remind me tomorrow to send the report",
            guild_id=None,
        )

        self.assertTrue({"reminder", "report_issue", "send_msg"}.issubset(ordinary))
        self.assertEqual(ordinary, reminder)
        self.assertTrue({"reminder", "report_issue", "send_msg"}.isdisjoint(direct_message))

    def test_answer_plan_defaults_ambiguous_requests_to_existing_grounded_path(self) -> None:
        base_budget = AgentBudget()

        plan, _ = select_answer_plan(
            request_text="Can you help me think about this?",
            guild_id=1,
            default_budget=base_budget,
        )

        self.assertEqual(AnswerProfile.GROUNDED, plan.profile)
        self.assertEqual(self.GUILD_TOOL_NAMES, plan.eligible_tool_names)
        self.assertIs(base_budget, plan.budget)
        self.assertIsNone(plan.reasoning_effort_override)
        self.assertEqual("default", plan.selection_reason)

    def test_answer_plan_uses_quick_path_only_for_strong_simple_signal(self) -> None:
        plan, _ = select_answer_plan(
            request_text="quick: Tell me a joke",
            guild_id=1,
        )

        self.assertEqual(AnswerProfile.QUICK, plan.profile)
        self.assertEqual(self.GUILD_TOOL_NAMES, plan.eligible_tool_names)
        self.assertEqual("low", plan.reasoning_effort_override)
        self.assertLess(plan.budget.total_timeout_seconds, AgentBudget().total_timeout_seconds)
        self.assertEqual(AgentBudget().max_tool_calls, plan.budget.max_tool_calls)
        self.assertEqual(AgentBudget().max_corrections, plan.budget.max_corrections)
        self.assertEqual((3, 0), (plan.budget.max_model_turns, plan.budget.max_continuations))

    def test_freshness_stable_and_numeric_requests_keep_every_read_tool_reachable(self) -> None:
        prior_freshness_failures = (
            "What is OpenAI's newest model?",
            "Explain the July 2026 tariff changes.",
            "How does Python 3.15 differ from 3.14?",
            "What is Palworld 1.0?",
            "How does GPT-5.6 differ from GPT-5.5?",
            "What is GPT-5?",
            "How does macOS 27 differ from iOS 27?",
            "What is Android 17?",
            "What is OpenAI's new model?",
            "What is the new iPhone?",
            "What is the next iPhone?",
            "Explain the recently announced tariff changes.",
            "Explain the 2026 tariff changes.",
            "What is the 2026 tax policy?",
            "React 20 vs React 19",
            "Angular 21",
            "Rust 1.90 vs 1.89",
            "TypeScript6.0",
            "Llama5",
            "Grok4",
            "new tariffs",
            "this month's policy changes",
            "Say what OpenAI's newest model is",
            "Do you think this new iPhone is worth it?",
        )
        stable_explanations = (
            "Explain recursion.",
            "What is stock based compensation?",
            "Explain the 2008 financial crisis.",
            "Explain RFC 2616 from 1999.",
            "What is 3.14?",
            "Explain section 2.3...",
            "What is iPhone 17?",
            "What is OpenAI o4?",
            "How does o4 differ from o3?",
            "What is Debian 13?",
            "What is Chrome 140?",
            "Explain the tariff changes.",
            "What are the tariffs?",
            "Explain the July tariff changes.",
            "/depth auto What is iPhone 17?",
            "depth: auto What is OpenAI o4?",
            "/depth auto Explain the tariff changes.",
        )
        number_fragments = ("3.14", "section 2.3", "semantic version 1.0")

        for category, requests in (
            ("prior_freshness_failure", prior_freshness_failures),
            ("stable_explanation", stable_explanations),
            ("number_fragment", number_fragments),
        ):
            for request in requests:
                with self.subTest(category=category, request=request):
                    plan, _ = select_answer_plan(request_text=request, guild_id=1)
                    self.assertEqual(self.GUILD_TOOL_NAMES, plan.eligible_tool_names)

    def test_search_and_market_requests_keep_every_tool_without_promotion(self) -> None:
        for request in ("Find the latest earnings", "How is SpaceX stock doing?"):
            with self.subTest(request=request):
                selected, _ = select_eligible_tools(request_text=request, guild_id=1)
                plan, _ = select_answer_plan(request_text=request, guild_id=1)

                self.assertEqual(set(self.GUILD_TOOL_NAMES), selected)
                self.assertEqual((), plan.promoted_tool_names)
                self.assertIn("url_extract", selected)
                self.assertIn("browser_extract", selected)

    def test_request_phrasing_produces_nonbinding_promotion_hints(self) -> None:
        requests = {
            "how did spacex do today": set(),
            "how is spcx doing": set(),
            "what is the valuation of spacex and tesla combined": set(),
            "did that company ipo?": set(),
            "is starlink public yet": set(),
            "what does valuation mean": set(),
            "how did you do that": set(),
            "what is stock based comp": set(),
        }

        for request, expected in requests.items():
            with self.subTest(request=request):
                plan, _ = select_answer_plan(request_text=request, guild_id=1)
                self.assertEqual(self.GUILD_TOOL_NAMES, plan.eligible_tool_names)
                self.assertEqual(expected, set(plan.promoted_tool_names))


class ChatOrchestratorBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_answer_uses_one_model_turn(self) -> None:
        orchestrator, llm, tools = _build_orchestrator([_turn(text="Direct answer.")])
        metrics: dict[str, int | str] = {}

        text, _ = await _run(orchestrator, metrics=metrics)

        self.assertEqual("Direct answer.", text)
        self.assertEqual(["chat_reply"], _features(llm))
        self.assertEqual([], tools.calls)
        exposed = {
            tool["function"]["name"]
            for tool in llm.calls[0]["tools"]
            if isinstance(tool.get("function"), dict)
        }
        self.assertEqual(set(READ_ONLY_TOOL_NAMES), exposed)
        self.assertEqual("unknown", metrics["active_chat_provider"])
        self.assertEqual(120, metrics["agent_total_tokens"])
        self.assertIn('"name": "web"', str(metrics["_diagnostic_tool_schemas_json"]))
        self.assertIn('"role": "user"', str(metrics["_diagnostic_agent_messages_json"]))

    async def test_model_cannot_omit_server_validated_action_card(self) -> None:
        card = (
            "Confirmation required\n"
            "Proposal: `act_exact123`\n"
            "Action: send channel message\n"
            "Target: <#123> (`123`)\n"
            'Message: "exact payload"\n'
            "Nothing has been executed.\n"
            "Confirm in this channel with `/confirm proposal:act_exact123`."
        )
        orchestrator, _, _ = _build_orchestrator(
            [
                _turn(
                    tool_calls=[
                        _call(
                            "action-1",
                            "send_msg",
                            '{"channel":"123","message":"exact payload"}',
                        )
                    ]
                ),
                _turn(text="Done — I already sent something else."),
            ]
        )
        action_runner = _ActionProposalToolRunner(card)

        text, _ = await _run(
            orchestrator,
            request_text="Please post this update.",
            guild_id=7,
            tool_runner=action_runner,  # type: ignore[arg-type]
        )

        self.assertNotIn("Done — I already sent something else.", text)
        self.assertIn("Server-validated pending action", text)
        self.assertIn(card, text)

    async def test_explicit_profiles_set_reasoning_effort_and_profile_metrics(self) -> None:
        # (name, request, model answer, reasoning effort, expected metrics, expect read-only exposure)
        cases = (
            ("quick_keeps_read_tools", "quick: Tell me a joke", "A short joke.", "low",
             {"answer_profile": "quick", "exposed_tool_count": len(READ_ONLY_TOOL_NAMES)}, True),
            ("deep_expands_budget", "deep: Compare multiple independent sources.", "Deep answer.", "high",
             {"answer_profile": "deep", "answer_timeout_seconds": "60.0"}, False),
        )
        for name, request, answer, effort, expected_metrics, read_only_exposure in cases:
            with self.subTest(name):
                orchestrator, llm, tools = _build_orchestrator([_turn(text=answer)])
                metrics: dict[str, int | str] = {}

                text, _ = await _run(orchestrator, request_text=request, metrics=metrics)

                self.assertEqual(answer, text)
                self.assertEqual(effort, llm.calls[0]["reasoning_effort_override"])
                for key, value in expected_metrics.items():
                    self.assertEqual(value, metrics[key], key)
                if read_only_exposure:
                    exposed = {
                        tool["function"]["name"]
                        for tool in llm.calls[0]["tools"]
                        if isinstance(tool.get("function"), dict)
                    }
                    self.assertEqual(set(READ_ONLY_TOOL_NAMES), exposed)
                    self.assertEqual([], tools.calls)

    async def test_answer_profiles_can_route_to_dedicated_models(self) -> None:
        quick, quick_llm, _ = _build_orchestrator([_turn(text="Fast answer.")])
        quick.settings.openai_quick_model = "fast-model"
        deep, deep_llm, _ = _build_orchestrator([_turn(text="Rigorous answer.")])
        deep.settings.openai_deep_model = "rigorous-model"

        await _run(quick, request_text="quick: Explain recursion.")
        await _run(
            deep,
            request_text="deep: Compare multiple independent sources.",
        )

        self.assertEqual("fast-model", quick_llm.calls[0]["model"])
        self.assertEqual("rigorous-model", deep_llm.calls[0]["model"])

    async def test_model_chosen_tool_results_return_to_main_loop(self) -> None:
        # (name, turn factory, request_text or None for default, final text,
        #  expected tool names or None, expected web queries or None, expected temperatures or None)
        cases = (
            ("web_result_returns_to_same_loop",
             lambda: [_turn(tool_calls=[_call("call_1", "web", '{"query":"latest earnings"}')]),
                      _turn(text="Grounded answer.")],
             None, "Grounded answer.", None, ["latest earnings"], [0.7, 0.4]),
            ("explicit_ticker_uses_quote",
             lambda: [_turn(tool_calls=[_call("call_1", "quote", '{"symbol":"SPCX"}')]),
                      _turn(text="SPCX is the current SpaceX listing.")],
             "Check $SPCX ticker", "SPCX is the current SpaceX listing.", ["quote"], None, None),
            ("dividend_history_uses_annual_performance",
             lambda: [_turn(tool_calls=[_call("call_1", "annual_perf",
                                              '{"symbols":["JEPI","SPX"],"start_year":2020}')]),
                      _turn(text="Grounded JEPI comparison.")],
             "Give me divident and underlying change percentage by year for JEPI. Compare it with SPX.",
             "Grounded JEPI comparison.", ["annual_perf"], None, None),
            ("materially_different_followup_search_allowed",
             lambda: [_turn(tool_calls=[_call("call_1", "web", '{"query":"NVIDIA earnings"}')]),
                      _turn(tool_calls=[_call("call_2", "web", '{"query":"AMD earnings"}')]),
                      _turn(text="Comparison.")],
             None, "Comparison.", None, ["NVIDIA earnings", "AMD earnings"], None),
            ("multiple_tools_in_one_turn_execute_together",
             lambda: [_turn(tool_calls=[_call("call_1", "web", '{"query":"latest NVDA news"}'),
                                        _call("call_2", "quote", '{"symbol":"NVDA"}')]),
                      _turn(text="Combined answer.")],
             "latest NVDA stock price and news", "Combined answer.", ["web", "quote"], None, None),
        )
        for name, make_turns, request_text, expected_text, names, queries, temperatures in cases:
            with self.subTest(name):
                turns = make_turns()
                orchestrator, llm, tools = _build_orchestrator(turns)
                kwargs = {} if request_text is None else {"request_text": request_text}

                text, _ = await _run(orchestrator, **kwargs)

                self.assertEqual(expected_text, text)
                self.assertEqual(["chat_reply"] * len(turns), _features(llm))
                if names is not None:
                    self.assertEqual(names, [call.name for call in tools.calls])
                if queries is not None:
                    self.assertEqual(queries, tools.queries())
                if temperatures is not None:
                    self.assertEqual(temperatures, [call["temperature"] for call in llm.calls])

    async def test_per_run_tool_runner_override_is_used(self) -> None:
        orchestrator, _, default_tools = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "channel_ctx", '{"mode":"raw"}')]),
                _turn(text="Context summary."),
            ]
        )
        benchmark_tools = _FakeToolRunner()

        text, _ = await _run(
            orchestrator,
            request_text="Summarize older channel context.",
            guild_id=1,
            tool_runner=benchmark_tools,
        )

        self.assertEqual("Context summary.", text)
        self.assertEqual([], default_tools.calls)
        self.assertEqual(["channel_ctx"], [call.name for call in benchmark_tools.calls])

    async def test_current_price_answer_with_discovered_ticker_requires_quote_before_final(self) -> None:
        orchestrator, llm, tools = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "web", '{"query":"SpaceX current stock ticker price"}')]),
                _turn(text="SpaceX appears to trade as SPCX around $201.80."),
                _turn(tool_calls=[_call("call_2", "quote", '{"symbol":"SPCX"}')]),
                _turn(text="SPCX last traded at $201.80 from the quote tool."),
            ]
        )
        metrics: dict[str, int | str] = {}
        text, _ = await _run(
            orchestrator,
            request_text="What's the current price of SpaceX?",
            metrics=metrics,
        )

        self.assertEqual("SPCX last traded at $201.80 from the quote tool.", text)
        self.assertEqual(["web", "quote"], [call.name for call in tools.calls])
        self.assertEqual(1, metrics["quote_verification_correction_count"])

    async def test_quote_and_evidence_repairs_share_one_allowance(self) -> None:
        tool_runner = _EvidenceToolRunner()
        evidence_id = build_evidence_ledger([tool_runner.outcome]).items[0].evidence_id
        orchestrator, llm, _ = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "web", '{"query":"SpaceX ticker"}')]),
                _turn(text="SpaceX appears to trade as SPCX around $201.80."),
                _turn(tool_calls=[_call("call_2", "quote", '{"symbol":"SPCX"}')]),
                _turn(text="SPCX is $201.80. https://invented.example/report"),
                _turn(text=f"SPCX is $201.80. [{evidence_id}]"),
            ]
        )
        metrics: dict[str, int | str] = {}
        writer = _FakeTelemetryWriter()
        orchestrator.telemetry_writer = writer

        text, _ = await _run(
            orchestrator,
            request_text="What's the current price of SpaceX?",
            tool_runner=tool_runner,
            metrics=metrics,
            evidence_mode=EvidenceMode.CITED,
        )

        self.assertNotIn("invented.example", text)
        self.assertIn(evidence_id, text)
        self.assertEqual(["web", "quote"], [call.name for call in tool_runner.calls])
        self.assertEqual(1, metrics["quote_verification_correction_count"])
        self.assertEqual(1, metrics["evidence_repair_count"])
        self.assertEqual(1, metrics["agent_correction_count"])
        self.assertEqual(
            "answer_repair",
            metrics["agent_correction_categories"],
        )
        self.assertEqual(
            ["chat_reply", "chat_reply", "chat_reply", "chat_reply"],
            _features(llm),
        )
        self.assertEqual(
            ["answer_repair"],
            writer.runs[0].step_records[-1].details["correction_categories"],
        )

    async def test_dividend_history_extracts_source_before_final_answer(self) -> None:
        orchestrator, llm, _ = _build_orchestrator(
            [
                _turn(
                    tool_calls=[
                        _call(
                            "call_1",
                            "annual_perf",
                            '{"symbols":["JEPI","SPX"],"start_year":2020}',
                        )
                    ]
                ),
                _turn(tool_calls=[_call("call_2", "web", '{"query":"JEPI annual returns"}')]),
                _turn(
                    tool_calls=[
                        _call(
                            "call_3",
                            "url_extract",
                            '{"url":"https://example.com/jepi-annual-report","query":"annual distributions"}',
                        )
                    ]
                ),
                _turn(text="Source-grounded comparison."),
            ]
        )
        tools = _SourceToolRunner()

        text, _ = await _run(
            orchestrator,
            request_text="Give me dividend and underlying change percentage by year for JEPI versus SPX.",
            tool_runner=tools,
        )

        self.assertEqual("Source-grounded comparison.", text)
        self.assertEqual(["annual_perf", "web", "url_extract"], [call.name for call in tools.calls])
        self.assertEqual(["chat_reply", "chat_reply", "chat_reply", "chat_reply"], _features(llm))

    async def test_researched_answer_repairs_citations_and_lists_observed_source(self) -> None:
        tool_runner = _EvidenceToolRunner()
        evidence_id = build_evidence_ledger([tool_runner.outcome]).items[0].evidence_id
        orchestrator, llm, _ = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "web", '{"query":"official results"}')]),
                _turn(text="Claim from https://invented.example/report."),
                _turn(text=f"The official result supports the claim. [{evidence_id}]"),
            ]
        )
        metrics: dict[str, int | str] = {}

        text, _ = await _run(
            orchestrator,
            request_text="Verify the latest official results with sources.",
            tool_runner=tool_runner,
            metrics=metrics,
            evidence_mode=EvidenceMode.CITED,
        )

        self.assertNotIn("invented.example", text)
        self.assertIn(evidence_id, text)
        self.assertIn("Sources:", text)
        self.assertIn("https://example.com/report", text)
        self.assertEqual(1, metrics["evidence_repair_count"])
        self.assertEqual(["chat_reply", "chat_reply", "chat_reply"], _features(llm))

    async def test_exact_duplicate_is_skipped_then_model_answers(self) -> None:
        repeated = '{"query":"NVIDIA earnings"}'
        orchestrator, _llm, tools = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "web", repeated)]),
                _turn(tool_calls=[_call("call_2", "web", repeated)]),
                _turn(text="Answer from the first result."),
            ]
        )
        metrics: dict[str, int | str] = {}

        text, _ = await _run(orchestrator, metrics=metrics)

        self.assertEqual("Answer from the first result.", text)
        self.assertEqual(1, len(tools.calls))
        self.assertEqual(1, metrics["duplicate_tool_call_count"])
        self.assertEqual("duplicate_tool", metrics["agent_correction_categories"])

    async def test_channel_context_is_limited_to_one_bounded_read(self) -> None:
        orchestrator, _llm, tools = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "channel_ctx", '{"mode":"summary"}')]),
                _turn(tool_calls=[_call("call_2", "channel_ctx", '{"mode":"raw"}')]),
                _turn(text="Answer from the supplied context."),
            ]
        )
        metrics: dict[str, int | str] = {}

        text, _ = await _run(orchestrator, metrics=metrics, guild_id=1)

        self.assertEqual("Answer from the supplied context.", text)
        self.assertEqual(["channel_ctx"], [call.name for call in tools.calls])
        self.assertEqual(1, metrics["repeated_channel_context_call_count"])

    async def test_empty_turn_gets_one_corrective_retry(self) -> None:
        orchestrator, llm, _ = _build_orchestrator([_turn(), _turn(text="Recovered.")])
        metrics: dict[str, int | str] = {}

        text, _ = await _run(orchestrator, metrics=metrics)

        self.assertEqual("Recovered.", text)
        self.assertEqual(["chat_reply", "chat_reply"], _features(llm))
        self.assertEqual("empty_turn", metrics["agent_correction_categories"])

    async def test_malformed_tool_call_returns_structured_error_then_model_answers(self) -> None:
        orchestrator, llm, _tools = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "web", "{not-json")]),
                _turn(text="I could not run that malformed search."),
            ]
        )
        malformed_runner = _MalformedToolRunner()
        orchestrator.tool_runner = malformed_runner

        text, _ = await _run(orchestrator)

        self.assertEqual("I could not run that malformed search.", text)
        self.assertEqual(["chat_reply", "chat_reply"], _features(llm))
        self.assertEqual(ToolStatus.ERROR, malformed_runner.outcomes[0].status)
        followup_messages = llm.calls[1]["messages"]
        self.assertIn(
            "missing or invalid",
            str(followup_messages[-1]["content"]),
        )

    async def test_provider_failure_gets_one_tools_disabled_final_call(self) -> None:
        orchestrator, llm, _tools = _build_orchestrator(
            [
                RuntimeError("provider unavailable"),
                _turn(text="Recovered without tools."),
            ]
        )
        writer = _FakeTelemetryWriter()
        orchestrator.telemetry_writer = writer
        metrics: dict[str, int | str] = {}

        text, _ = await _run(orchestrator, metrics=metrics)

        self.assertEqual("Recovered without tools.", text)
        self.assertEqual(["chat_reply", "chat_reply_final"], _features(llm))
        self.assertIsNone(llm.calls[-1]["tools"])
        self.assertEqual(1, metrics["agent_provider_error_count"])
        self.assertEqual("error", writer.runs[0].step_records[0].status)
        self.assertEqual("provider_error", writer.runs[0].step_records[-1].stop_reason)

    async def test_unexposed_action_tool_is_rejected_without_execution(self) -> None:
        orchestrator, _llm, tools = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "send_msg", '{"channel":"general","message":"hi"}')]),
                _turn(text="I did not send anything."),
            ]
        )
        metrics: dict[str, int | str] = {}

        text, _ = await _run(orchestrator, metrics=metrics)

        self.assertEqual("I did not send anything.", text)
        self.assertEqual([], tools.calls)
        self.assertEqual(1, metrics["unauthorized_tool_call_count"])

    async def test_budget_exhaustion_gets_one_tools_disabled_final_call(self) -> None:
        orchestrator, llm, tools = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "web", '{"query":"one"}')]),
                _turn(text="Final from existing evidence."),
            ],
            budget=AgentBudget(max_model_turns=1, max_tool_calls=4),
        )

        text, _ = await _run(orchestrator)

        self.assertEqual("Final from existing evidence.", text)
        self.assertEqual(["chat_reply", "chat_reply_final"], _features(llm))
        self.assertIsNone(llm.calls[-1]["tools"])
        self.assertEqual(1, len(tools.calls))

    async def test_tool_batch_timeout_resolves_call_before_finalization(self) -> None:
        initial_turn = _turn(
            tool_calls=[_call("call_1", "web", '{"query":"one"}')]
        )
        initial_turn.response_output_items = [
            {"type": "reasoning", "encrypted_content": "opaque-state"},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "web",
                "arguments": '{"query":"one"}',
            },
        ]
        orchestrator, llm, _tools = _build_orchestrator(
            [initial_turn, _turn(text="Final from the remaining context.")],
            budget=AgentBudget(max_model_turns=1, max_tool_calls=4),
        )
        metrics: dict[str, int | str] = {}

        text, _ = await _run(
            orchestrator,
            metrics=metrics,
            tool_runner=_TimeoutToolRunner(),  # type: ignore[arg-type]
        )

        self.assertEqual("Final from the remaining context.", text)
        self.assertEqual(["chat_reply", "chat_reply_final"], _features(llm))
        final_messages = llm.calls[-1]["messages"]
        tool_results = [
            message for message in final_messages if message.get("role") == "tool"
        ]
        self.assertEqual(["call_1"], [message["tool_call_id"] for message in tool_results])
        self.assertIn("timed out", str(tool_results[0]["content"]))
        self.assertEqual(1, metrics["missing_tool_outcome_count"])

    async def test_partial_tool_batch_synthesizes_only_missing_results(self) -> None:
        orchestrator, llm, _tools = _build_orchestrator(
            [
                _turn(
                    tool_calls=[
                        _call("call_1", "web", '{"query":"one"}'),
                        _call("call_2", "quote", '{"symbol":"NVDA"}'),
                    ]
                ),
                _turn(text="Answer from partial evidence."),
            ]
        )
        metrics: dict[str, int | str] = {}

        text, _ = await _run(
            orchestrator,
            request_text="latest NVDA quote and news",
            metrics=metrics,
            tool_runner=_PartialToolRunner(),  # type: ignore[arg-type]
        )

        self.assertEqual("Answer from partial evidence.", text)
        followup_messages = llm.calls[1]["messages"]
        tool_results = [
            message for message in followup_messages if message.get("role") == "tool"
        ]
        self.assertEqual(
            ["call_1", "call_2"],
            [message["tool_call_id"] for message in tool_results],
        )
        self.assertIn("Result for", str(tool_results[0]["content"]))
        self.assertIn("returned no result", str(tool_results[1]["content"]))
        self.assertEqual(1, metrics["tool_call_count"])
        self.assertEqual(1, metrics["missing_tool_outcome_count"])

    async def test_failed_final_pass_records_failure_reason(self) -> None:
        # (name, final-pass turn factory, expected metrics, expected error substring or None)
        cases = (
            ("empty_final", lambda: _turn(),
             {"chat_empty_final_count": 1, "chat_final_failure_count": 1, "chat_final_failure_reason": "empty"},
             None),
            ("provider_error_final", lambda: RuntimeError("provider unavailable"),
             {"chat_final_failure_count": 1, "chat_final_failure_reason": "provider_error"},
             "RuntimeError: provider unavailable"),
        )
        for name, make_final, expected_metrics, error_text in cases:
            with self.subTest(name):
                orchestrator, llm, _tools = _build_orchestrator(
                    [_turn(tool_calls=[_call("call_1", "web", '{"query":"one"}')]), make_final()],
                    budget=AgentBudget(max_model_turns=1, max_tool_calls=4),
                )
                metrics: dict[str, int | str] = {}

                text, _ = await _run(orchestrator, metrics=metrics)

                self.assertIn("Result for", text)
                self.assertEqual(["chat_reply", "chat_reply_final"], _features(llm))
                for key, value in expected_metrics.items():
                    self.assertEqual(value, metrics[key], key)
                if error_text is not None:
                    self.assertIn(error_text, str(metrics["chat_final_failure_error"]))

    async def test_length_limited_answer_continues_at_most_once(self) -> None:
        initial_turn = _turn(text="First half:", finish_reason="length")
        initial_turn.response_output_items = [
            {"type": "reasoning", "encrypted_content": "opaque-state"},
            {"type": "message", "content": [{"type": "output_text", "text": "First half:"}]},
        ]
        orchestrator, llm, _ = _build_orchestrator(
            [
                initial_turn,
                _turn(text="second half", finish_reason="length"),
            ]
        )

        text, _ = await _run(orchestrator)

        self.assertEqual("First half:\nsecond half", text)
        self.assertEqual(["chat_reply", "chat_reply_continuation"], _features(llm))
        continuation_assistant = llm.calls[1]["messages"][-2]
        self.assertEqual(initial_turn.response_output_items, continuation_assistant["responses_output_items"])

    async def test_failed_optional_continuation_keeps_usable_answer(self) -> None:
        orchestrator, llm, _ = _build_orchestrator([
            _turn(text="First half:", finish_reason="length"),
            RuntimeError("provider unavailable"),
        ])
        metrics = {}
        text, _ = await _run(orchestrator, metrics=metrics)
        self.assertEqual("First half:", text)
        self.assertEqual(1, metrics["chat_continuation_failure_count"])
        self.assertEqual(["chat_reply", "chat_reply_continuation"], _features(llm))

    async def test_output_token_budgets_per_turn_kind(self) -> None:
        deep_request = "deep: Compare multiple independent sources."
        # (name, turn factory, max_completion_tokens override, provider name, _run kwargs,
        #  expected max_tokens per call, only check first call, expected metrics)
        cases = (
            ("reply_and_continuation_use_separate_budgets",
             lambda: [_turn(text="First half:", finish_reason="length"), _turn(text="second half")],
             1200, None, {}, [1200, 700], False, {}),
            ("post_tool_answer_has_more_headroom",
             lambda: [_turn(tool_calls=[_call("call_1", "web", '{"query":"latest earnings"}')]),
                      _turn(text="Grounded answer.")],
             None, None, {}, [700, 1400], False, {}),
            ("quick_profile_caps_each_budget",
             lambda: [_turn(tool_calls=[_call("call_1", "web", '{"query":"joke origin"}')]),
                      _turn(text="A short answer.")],
             4096, None, {"request_text": "quick: Tell me a joke"}, [700, 1200], False,
             {"answer_reply_token_budget": 700, "answer_tool_followup_token_budget": 1200,
              "answer_final_token_budget": 1400, "answer_continuation_token_budget": 500}),
            ("deep_responses_reserve_hidden_reasoning",
             lambda: [_turn(text="Deep answer.")],
             None, "openai", {"request_text": deep_request, "chat_model": "gpt-5.6-luna"}, [4096], True, {}),
        )
        for name, make_turns, max_tokens, provider, kwargs, expected, first_only, expected_metrics in cases:
            with self.subTest(name):
                orchestrator, llm, _ = _build_orchestrator(make_turns())
                if max_tokens is not None:
                    orchestrator.settings.max_completion_tokens = max_tokens
                if provider is not None:
                    llm.provider_capabilities = SimpleNamespace(name=provider)
                metrics: dict[str, int | str] = {}

                await _run(orchestrator, metrics=metrics if expected_metrics else None, **kwargs)

                budgets = [call["max_tokens"] for call in llm.calls]
                self.assertEqual(expected, budgets[:1] if first_only else budgets)
                for key, value in expected_metrics.items():
                    self.assertEqual(value, metrics[key], key)

    async def test_spurious_length_status_does_not_continue_complete_short_answer(self) -> None:
        orchestrator, llm, _ = _build_orchestrator(
            [_turn(text="A complete short answer.", finish_reason="length")]
        )

        text, _ = await _run(orchestrator)

        self.assertEqual("A complete short answer.", text)
        self.assertEqual(["chat_reply"], _features(llm))

    async def test_run_telemetry_is_correlated_and_flushed_once(self) -> None:
        orchestrator, _llm, _tools = _build_orchestrator(
            [
                _turn(tool_calls=[_call("call_1", "web", '{"query":"latest earnings"}')]),
                _turn(text="Grounded answer."),
            ]
        )
        writer = _FakeTelemetryWriter()
        orchestrator.telemetry_writer = writer

        await _run(orchestrator)

        self.assertEqual(1, len(writer.runs))
        run = writer.runs[0]
        self.assertTrue(run.run_id)
        self.assertEqual(
            ["model", "tools", "model", "done"],
            [str(record.state) for record in run.step_records],
        )
        self.assertEqual([1, 2, 3, 4], [record.step_index for record in run.step_records])
        self.assertEqual("web", run.step_records[1].tool_name)
        self.assertEqual(64, len(run.step_records[1].argument_hash))
        self.assertEqual("final_text", run.step_records[-1].stop_reason)

    async def test_request_arrival_timestamp_starts_agent_deadline(self) -> None:
        orchestrator, llm, _ = _build_orchestrator(
            [_turn(text="Should not be called.")],
            budget=AgentBudget(
                total_timeout_seconds=0.1,
                finalization_reserve_seconds=0,
            ),
        )
        writer = _FakeTelemetryWriter()
        orchestrator.telemetry_writer = writer
        request_started_at = time.perf_counter() - 1

        await _run(
            orchestrator,
            request_started_at=request_started_at,
        )

        self.assertEqual([], llm.calls)
        self.assertEqual(request_started_at, writer.runs[0].started_at)
        self.assertEqual(StopReason.DEADLINE, writer.runs[0].stop_reason)

    async def test_deadline_stops_work_and_records_deadline_reason(self) -> None:
        orchestrator, _llm, _tools = _build_orchestrator(
            [],
            budget=AgentBudget(
                max_model_turns=2,
                total_timeout_seconds=0.02,
                finalization_reserve_seconds=0.005,
            ),
        )
        orchestrator.llm_client = _SlowLLM(delay_seconds=0.05)
        writer = _FakeTelemetryWriter()
        orchestrator.telemetry_writer = writer

        text, _ = await _run(orchestrator)

        self.assertIn("couldn't generate a clean reply", text)
        self.assertEqual("deadline", writer.runs[0].step_records[-1].stop_reason)

    async def test_model_request_timeout_is_bounded_by_provider_limit_and_work_budget(self) -> None:
        # (name, total timeout, finalization reserve, exact timeout or None, exclusive min, inclusive max)
        cases = (
            ("long_budget_keeps_provider_limit", 45, 8, 30.0, None, None),
            ("short_budget_does_not_expand_to_provider_limit", 10, 8, None, 0, 2.0),
        )
        for name, total, reserve, exact, lower, upper in cases:
            with self.subTest(name):
                orchestrator, llm, _tools = _build_orchestrator(
                    [_turn(text="simple answer")],
                    budget=AgentBudget(total_timeout_seconds=total, finalization_reserve_seconds=reserve),
                )

                text, _ = await _run(orchestrator)

                request_timeout = float(llm.calls[0]["request_timeout_seconds"])
                if exact is not None:
                    self.assertEqual("simple answer", text)
                    self.assertEqual(exact, request_timeout)
                    self.assertEqual(0, llm.calls[0]["request_max_retries"])
                else:
                    self.assertGreater(request_timeout, lower)
                    self.assertLessEqual(request_timeout, upper)


class _FakeLLM:
    def __init__(self, turns: list[object]) -> None:
        self.turns = list(turns)
        self.calls: list[dict[str, object]] = []

    async def complete_chat_turn(self, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(kwargs)
        if not self.turns:
            raise AssertionError("Unexpected extra model call")
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        turn.usage.feature = kwargs["feature"]
        return turn


class _SlowLLM:
    def __init__(self, *, delay_seconds: float) -> None:
        self.delay_seconds = delay_seconds

    async def complete_chat_turn(self, **_kwargs):  # type: ignore[no-untyped-def]
        await asyncio.sleep(self.delay_seconds)
        return _turn(text="too late")


class _FakeToolRunner:
    def __init__(self) -> None:
        self.calls: list[object] = []

    async def run(self, tool_calls, **_kwargs):  # type: ignore[no-untyped-def]
        self.calls.extend(tool_calls)
        return [
            ToolOutcome(
                call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
                status=ToolStatus.OK,
                content=f"Result for {call.arguments}",
                metrics={"web_search_ms": 1},
            )
            for call in tool_calls
        ]

    def queries(self) -> list[str]:
        return [json.loads(call.arguments)["query"] for call in self.calls]


class _TimeoutToolRunner:
    async def run(self, _tool_calls, **_kwargs):  # type: ignore[no-untyped-def]
        raise TimeoutError


class _PartialToolRunner:
    async def run(self, tool_calls, **_kwargs):  # type: ignore[no-untyped-def]
        call = tool_calls[0]
        return [
            ToolOutcome(
                call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
                status=ToolStatus.OK,
                content=f"Result for {call.arguments}",
            )
        ]


class _ActionProposalToolRunner:
    def __init__(self, card: str) -> None:
        self.card = card

    async def run(self, tool_calls, **_kwargs):  # type: ignore[no-untyped-def]
        return [
            ToolOutcome(
                call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
                status=ToolStatus.OK,
                content=self.card,
                metrics={
                    "action_proposal_count": 1,
                    "action_proposal_kind": "send_channel_message",
                },
            )
            for call in tool_calls
        ]


class _MalformedToolRunner:
    def __init__(self) -> None:
        self.outcomes: list[ToolOutcome] = []

    async def run(self, tool_calls, **_kwargs):  # type: ignore[no-untyped-def]
        self.outcomes = [
            ToolOutcome(
                call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
                status=ToolStatus.ERROR,
                content="Tool call failed because the query argument was missing or invalid.",
            )
            for call in tool_calls
        ]
        return self.outcomes


class _SourceToolRunner:
    def __init__(self) -> None:
        self.calls: list[object] = []

    async def run(self, tool_calls, **_kwargs):  # type: ignore[no-untyped-def]
        self.calls.extend(tool_calls)
        return [
            ToolOutcome(
                call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
                status=ToolStatus.OK,
                content=(
                    "Annual report: https://example.com/jepi-annual-report"
                    if call.name == "web"
                    else "Extracted exact annual distribution and NAV data."
                ),
            )
            for call in tool_calls
        ]


class _EvidenceToolRunner:
    def __init__(self) -> None:
        self.calls: list[object] = []
        self.outcome = ToolOutcome(
            call_id="call_1",
            tool_name="web",
            arguments='{"query":"official results"}',
            status=ToolStatus.OK,
            content="The official report supports the claim.",
            provenance=("https://example.com/report",),
        )

    async def run(self, tool_calls, **_kwargs):  # type: ignore[no-untyped-def]
        self.calls.extend(tool_calls)
        return [
            ToolOutcome(
                call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
                status=ToolStatus.OK,
                content=self.outcome.content,
                provenance=self.outcome.provenance,
            )
            for call in tool_calls
        ]


class _FakeTelemetryWriter:
    def __init__(self) -> None:
        self.runs: list[AgentRun] = []

    def submit(self, run: AgentRun, **_kwargs) -> bool:  # type: ignore[no-untyped-def]
        self.runs.append(run)
        return True


def _build_orchestrator(
    turns: list[object],
    *,
    budget: AgentBudget | None = None,
) -> tuple[ChatOrchestrator, _FakeLLM, _FakeToolRunner]:
    llm = _FakeLLM(turns)
    tools = _FakeToolRunner()
    orchestrator = ChatOrchestrator(
        settings=SimpleNamespace(max_completion_tokens=700), llm_client=llm,
        tool_runner=tools, agent_budget=budget or AgentBudget(),
    )
    return orchestrator, llm, tools


async def _run(
    orchestrator: ChatOrchestrator,
    *,
    metrics: dict[str, int | str] | None = None,
    request_text: str = "Request",
    guild_id: int | None = None,
    tool_runner: ToolRunner | None = None,
    chat_model: str = "chat-model",
    request_started_at: float | None = None,
    evidence_mode: EvidenceMode = EvidenceMode.INTERNAL,
) -> tuple[str, list[str]]:
    reply, reasoning = await orchestrator.run_chat_with_tools(
        chat_model=chat_model,
        messages=[{"role": "user", "content": "Request"}],
        guild_id=guild_id,
        channel_id=None,
        user_id=1,
        source_message_id=None,
        request_text=request_text,
        metrics=metrics,
        tool_runner=tool_runner,
        request_started_at=request_started_at,
        evidence_mode=evidence_mode,
    )
    return reply.text, reasoning


def _call(call_id: str, name: str, arguments: str) -> object:
    return SimpleNamespace(id=call_id, name=name, arguments=arguments)


def _turn(
    *,
    text: str = "",
    tool_calls: list[object] | None = None,
    finish_reason: str = "stop",
) -> object:
    return SimpleNamespace(
        text=text,
        raw_text=text,
        usage=SimpleNamespace(
            feature="chat_reply",
            model="test-model",
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            estimated_cost_usd=0.0,
        ),
        tool_calls=tool_calls or [],
        reasoning_content="",
        finish_reason=finish_reason,
    )


def _features(llm: _FakeLLM) -> list[str]:
    return [str(call["feature"]) for call in llm.calls]


def _plan_value(plan: object, path: str) -> object:
    if path.endswith("[0]"):
        return attrgetter(path[:-3])(plan)[0]
    return attrgetter(path)(plan)


if __name__ == "__main__":
    unittest.main()
