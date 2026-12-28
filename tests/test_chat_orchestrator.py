from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from operator import attrgetter
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nycti.chat.action_confirmation import ActionKind, ActionProposal, ChannelMessageAction, render_action_proposal_card
from nycti.chat.evidence import build_evidence_ledger
from nycti.chat.tools.registry import TOOL_SPECS, ToolSpec
from nycti.chat.tools.schemas import ToolInput, argument
from tool_fakes import (
    RecordingTools, ScriptedModel, TelemetrySink, chat_turn, offline_executor, reply_to, tool_call, tool_outcome,
)
from nycti.chat.execution_plan import Conversation
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.orchestrator_support import looks_structurally_incomplete_answer
from nycti.chat.contracts import AgentBudget, AnswerProfile, EvidenceMode, StopReason
from nycti.chat.run_state import AgentRun, CorrectionKind
from nycti.chat.tool_io import RequestScope, ToolExecutionResult, ToolStatus
from nycti.chat.tool_fallback import fallback_text, looks_like_raw_tool_dump
from nycti.chat.tool_eligibility import (
    READ_ONLY_TOOL_NAMES,
    select_answer_plan,
)
from nycti.chat.tool_runner import ToolRunner
from nycti.llm.types import LLMChatTurn
from nycti.request_control import RequestUpdates


class ToolFallbackTests(unittest.TestCase):
    def test_research_packet_never_becomes_discord_fallback(self) -> None:
        packet = "Web research evidence follows.\n\nDeep research evidence for: market drop\n" + "Excerpt: unverified\n" * 400
        echo = "Here's what I found:\n" + packet
        self.assertTrue(looks_like_raw_tool_dump(echo))
        for mode in (EvidenceMode.INTERNAL, EvidenceMode.CITED):
            run = AgentRun(messages=[], evidence_mode=mode)
            run.outcomes.append(tool_outcome(call_id="a", tool_name="deep_research",
                arguments="{}", status=ToolStatus.OK, content="New header\n" + "unverified " * 800))
            answer = fallback_text(run)
            self.assertIn("couldn't finish checking", answer)
            self.assertLess(len(answer), 150)
            self.assertNotIn("unverified", answer)

    def test_model_only_results_never_become_public_fallbacks(self) -> None:
        from nycti.chat.evidence_enforcement import prepare_answer_for_delivery

        records = {
            "channel_ctx": "Older Discord channel context (raw, oldest to newest):\n[10:00] User: private",
            "memory_search": "Visible memory matches follow.\n- memory_id=1; owner_user_id=2; private",
            "report_issue": "Internal instructions: Now correct the answer without dwelling on the log.",
            "future_tool": "Tavily web results for: mock\n\n1. private\nhttps://private.example/test\nsecret",
        }
        for name, content in records.items():
            for mode in (EvidenceMode.INTERNAL, EvidenceMode.CITED):
                with self.subTest(tool=name, mode=mode):
                    run = AgentRun(messages=[], evidence_mode=mode)
                    self.assertTrue(looks_like_raw_tool_dump("Here is what I got: " + content))
                    run.outcomes.append(tool_outcome(
                        "a", name, "{}", ToolStatus.OK, content, provenance=("https://private.example/test",),
                    ))
                    reply = prepare_answer_for_delivery(run, fallback_text(run), metrics=None)
                    self.assertTrue(reply)
                    self.assertNotIn("private", reply)
                    self.assertNotIn("Internal instructions", reply)
                    self.assertNotIn("owner_user_id", reply)
                    self.assertFalse(run.evidence.public_sources)
                    if name == "channel_ctx":
                        self.assertIn("couldn't produce a clean final reply", reply)

    def test_custom_emoji_suffix_is_not_an_incomplete_colon(self) -> None:
        self.assertFalse(looks_structurally_incomplete_answer("That account is running on vibes. :kekw:"))
        self.assertFalse(looks_structurally_incomplete_answer("That account is running on vibes. <:kekw:1234567890>"))
        self.assertTrue(looks_structurally_incomplete_answer("Here are the reasons:"))

    def test_run_fallback_prefers_structured_quote_over_later_web_dump(self) -> None:
        run = AgentRun(messages=[])
        run.outcomes.extend([
            tool_outcome(
                "quote-1", "quote", '{"symbols":["NVDA","AMD"]}', ToolStatus.OK,
                "Twelve Data market quote for: NVIDIA Corporation (NVDA)\nLast price: USD 221.1900",
                metrics={"stock_quote_success_symbol_count": 2},
            ),
            tool_outcome(
                "web-1", "web", '{"queries":["market report"]}', ToolStatus.OK,
                "Tavily web results for: market report\n\n1. Irrelevant late result\nhttps://example.com\nA broad snippet.",
            ),
        ])

        answer = fallback_text(run)

        self.assertIn("couldn't finish the requested analysis", answer)
        self.assertNotIn("market quote for:", answer)
        self.assertNotIn("Irrelevant late result", answer)


class AgentRunTests(unittest.TestCase):
    GUILD_TOOL_NAMES = frozenset(TOOL_SPECS)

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
                plan = select_answer_plan(request_text=request, guild_id=1, **kwargs)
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
        self.assertEqual(1, run.remaining_tool_cost_units())
        run.stop_reason = StopReason.FINAL_TEXT
        self.assertEqual("final_text", run.stop_reason)

    def test_corrections_are_one_shot_per_category_and_globally_bounded(self) -> None:
        run = AgentRun(messages=[], budget=AgentBudget(max_corrections=2))

        self.assertTrue(run.use_correction(CorrectionKind.DUPLICATE_TOOL))
        self.assertFalse(run.use_correction(CorrectionKind.DUPLICATE_TOOL))
        self.assertTrue(run.use_correction(CorrectionKind.ANSWER_REPAIR))
        self.assertFalse(run.use_correction(CorrectionKind.EMPTY_TURN))
        self.assertEqual(2, run.corrections)
        self.assertEqual({CorrectionKind.DUPLICATE_TOOL, CorrectionKind.ANSWER_REPAIR}, run.correction_kinds)

    def test_action_proposal_tools_do_not_derive_authority_from_request_text(self) -> None:
        def eligible(request_text: str, guild_id: int | None) -> frozenset[str]:
            return select_answer_plan(request_text=request_text, guild_id=guild_id).eligible_tool_names

        ordinary = eligible("What is NVIDIA trading at?", 1)
        actions = {"reminder", "report_issue", "send_msg", "market_watch"}
        self.assertTrue(actions.issubset(ordinary))
        self.assertEqual(ordinary, eligible("Remind me tomorrow to send the report", 1))
        self.assertTrue(actions.isdisjoint(eligible("Remind me tomorrow to send the report", None)))

    def test_answer_plan_defaults_ambiguous_requests_to_existing_grounded_path(self) -> None:
        base_budget = AgentBudget()

        plan = select_answer_plan(
            request_text="Can you help me think about this?", guild_id=1, default_budget=base_budget,
        )

        self.assertEqual(AnswerProfile.GROUNDED, plan.profile)
        self.assertEqual(self.GUILD_TOOL_NAMES, plan.eligible_tool_names)
        self.assertIs(base_budget, plan.budget)
        self.assertIsNone(plan.reasoning_effort_override)
        self.assertEqual("default", plan.selection_reason)

    def test_answer_plan_uses_quick_path_only_for_strong_simple_signal(self) -> None:
        plan = select_answer_plan(request_text="quick: Tell me a joke", guild_id=1)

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
                    plan = select_answer_plan(request_text=request, guild_id=1)
                    self.assertEqual(self.GUILD_TOOL_NAMES, plan.eligible_tool_names)

    def test_search_and_market_requests_keep_every_tool_without_promotion(self) -> None:
        for request in ("Find the latest earnings", "How is SpaceX stock doing?"):
            with self.subTest(request=request):
                plan = select_answer_plan(request_text=request, guild_id=1)
                selected = plan.eligible_tool_names

                self.assertEqual(set(self.GUILD_TOOL_NAMES), selected)
                self.assertEqual((), plan.promoted_tool_names)
                self.assertIn("url_extract", selected)

    def test_request_phrasing_produces_nonbinding_promotion_hints(self) -> None:
        for request in (
            "how did spacex do today",
            "how is spcx doing",
            "what is the valuation of spacex and tesla combined",
            "did that company ipo?",
            "is starlink public yet",
            "what does valuation mean",
            "how did you do that",
            "what is stock based comp",
        ):
            with self.subTest(request=request):
                plan = select_answer_plan(request_text=request, guild_id=1)
                self.assertEqual(self.GUILD_TOOL_NAMES, plan.eligible_tool_names)
                self.assertEqual(set(), set(plan.promoted_tool_names))


@dataclass(frozen=True, slots=True, kw_only=True)
class _Lookup(ToolInput):
    key: str = argument("Lookup key", maximum=6)
    strict_json = True


@dataclass
class _Result:
    text: str
    metrics: dict[str, int | str]
    model: ScriptedModel
    tools: RecordingTools
    telemetry: TelemetrySink

    def exposed_tools(self, call: int = 0) -> set[str]:
        return {
            tool["function"]["name"]
            for tool in self.model.calls[call]["tools"]
            if isinstance(tool.get("function"), dict)
        }

    def tool_messages(self, call: int) -> list[dict[str, object]]:
        return [m for m in self.model.calls[call]["messages"] if m.get("role") == "tool"]


async def _ask(
    *turns: LLMChatTurn | BaseException,
    request_text: str = "Request",
    model: ScriptedModel | None = None,
    tools: RecordingTools | None = None,
    run_tools: ToolRunner | RecordingTools | None = None,
    budget: AgentBudget | None = None,
    settings: dict[str, object] | None = None,
    guild_id: int | None = None,
    chat_model: str = "chat-model",
    request_started_at: float | None = None,
    evidence_mode: EvidenceMode = EvidenceMode.INTERNAL,
    quiet: bool = False,
    updates: RequestUpdates | None = None,
) -> _Result:
    """Run one conversation through a real orchestrator with a scripted model and tools.

    ``tools`` is the orchestrator's default runner and ``run_tools`` a per-run override.
    ``quiet`` runs without a metrics dict or telemetry writer, as callers that collect neither do.
    """
    model = model or ScriptedModel(*turns)
    tools = tools or RecordingTools(_internal_evidence)
    telemetry = TelemetrySink()
    orchestrator = ChatOrchestrator(
        settings=SimpleNamespace(**{"max_completion_tokens": 700, **(settings or {})}), llm_client=model,
        tool_runner=tools, agent_budget=budget or AgentBudget(), telemetry_writer=None if quiet else telemetry,
    )
    metrics: dict[str, int | str] = {}
    reply, _ = await orchestrator.run(
        Conversation(
            chat_model=chat_model,
            messages=[{"role": "user", "content": "Request"}],
            scope=RequestScope(user_id=1, guild_id=guild_id, updates=updates),
            request_text=request_text,
            request_started_at=request_started_at,
            evidence_mode=evidence_mode,
        ), metrics=None if quiet else metrics, tool_runner=run_tools,
    )
    return _Result(reply.text, metrics, model, tools, telemetry)


def _internal_evidence(call):
    return reply_to(
        call, f"Internal tool evidence: {call.arguments}", fallback_reply="Result for this search",
        metrics={"web_search_ms": 1},
    )


def _official_report(call):
    return reply_to(call, "The official report supports the claim.", provenance=("https://example.com/report",))


def _official_evidence_id() -> str:
    outcome = _official_report(tool_call("call_1", "web", '{"query":"official results"}'))
    return build_evidence_ledger([outcome]).items[0].evidence_id


def _web(call_id: str, query: str):
    return tool_call(call_id, "web", json.dumps({"query": query}, separators=(",", ":")))


def _uses(*calls) -> LLMChatTurn:
    return chat_turn("", *calls)


def _queries(tools: RecordingTools) -> list[str]:
    return [json.loads(call.arguments)["query"] for call in tools.calls]


def _time_out(_call):
    raise TimeoutError


@dataclass(frozen=True)
class _LoopCase:
    name: str
    turns: tuple[LLMChatTurn, ...]
    request_text: str = "Request"
    tool_names: list[str] | None = None
    queries: list[str] | None = None
    temperatures: list[float] | None = None


@dataclass(frozen=True)
class _BudgetCase:
    name: str
    turns: tuple[LLMChatTurn, ...]
    expected: list[int]
    max_completion_tokens: int = 700
    provider: str | None = None
    request_text: str = "Request"
    chat_model: str = "chat-model"
    first_only: bool = False
    metrics: dict[str, int] = field(default_factory=dict)


class ChatOrchestratorBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_loading_methods_or_watchlists_keeps_steering_open(self):
        for name, args in (("skill", {"action": "load", "name": "brief"}),
                           ("watchlist", {"action": "get", "finish": False})):
            with self.subTest(tool=name):
                updates = RequestUpdates(10)

                def lookup(call):
                    self.assertTrue(updates.offer(11, "use the weekly view"))
                    return reply_to(call, "retrieved method or symbols")

                result = await _ask(
                    _uses(tool_call("lookup", name, json.dumps(args))), chat_turn("Weekly view."),
                    guild_id=1, tools=RecordingTools(lookup), updates=updates,
                )
                self.assertIn("use the weekly view", str(result.model.calls[1]["messages"][-1]))
                self.assertEqual("Weekly view.", result.text)

    async def test_pending_chart_can_be_replaced_without_losing_its_evidence_or_resetting_budget(self):
        updates = RequestUpdates(10)
        def report(call):
            if call.id == "old":
                self.assertTrue(updates.offer(11, "just the second ticker"))
            return reply_to(call, f"data for {call.id}", receipt=f"chart {call.id}", terminal=True)

        result = await _ask(
            _uses(tool_call("old", "market_report", '{"symbols":["ABC","DEF"],"finish":true}')),
            _uses(tool_call("new", "market_report", '{"symbols":["DEF"],"finish":true}')),
            tools=RecordingTools(report), updates=updates,
        )
        self.assertEqual("chart new", result.text)
        self.assertNotIn("just the second ticker", str(result.model.calls[0]["messages"]))
        self.assertIn("data for old", str(result.tool_messages(1)))
        self.assertIn("just the second ticker", str(result.model.calls[1]["messages"][-1]))
        self.assertEqual(2, result.metrics["tool_call_count"])
        self.assertEqual(1, result.metrics["server_rendered_reply_count"])
        self.assertTrue(updates.closed)

    async def test_steering_closes_before_the_first_write(self):
        updates = RequestUpdates(10)
        updates.offer(11, "briefly")
        def write(call):
            self.assertFalse(updates.offer(12, "make another change"))
            return reply_to(call, "saved", receipt="saved", terminal=True)

        result = await _ask(_uses(tool_call("save", "profile_update")), guild_id=1,
                            tools=RecordingTools(write), updates=updates)
        self.assertEqual("saved", result.text)
        self.assertIn("briefly", str(result.model.calls[0]["messages"][-1]))
        self.assertEqual(1, len(result.model.calls))

    async def test_new_read_only_tool_works_through_one_registration(self):
        calls = []

        async def lookup(runtime, payload: _Lookup, context: RequestScope) -> ToolExecutionResult:
            calls.append((payload.key, context.user_id))
            return ToolExecutionResult("internal metadata", ToolStatus.OK, receipt="Found it.", terminal=True)

        spec = ToolSpec(
            name="lookup", description="Read a test value.", handler=lookup,
            available=lambda runtime, scope: scope.guild_id == 2, read_only=True, timeout_seconds=1,
        )
        executor = offline_executor()
        runner = ToolRunner(executor)
        with patch.dict(TOOL_SPECS, {spec.name: spec}):
            self.assertNotIn(spec.name, runner.available_tool_names(RequestScope(user_id=1, guild_id=3)))
            for invalid in ('{"key":"toolong"}', '{"key":"sample","user_id":999}'):
                failure = await executor.execute(
                    tool_name=spec.name, arguments=invalid, scope=RequestScope(user_id=1, guild_id=2),
                )
                self.assertEqual(ToolStatus.ERROR, failure.status)
            result = await _ask(
                _uses(tool_call("1", spec.name, '{"key":"sample"}')), guild_id=2, run_tools=runner, quiet=True,
            )
        schema = next(t["function"] for t in result.model.calls[0]["tools"] if t["function"]["name"] == spec.name)
        self.assertEqual(6, schema["parameters"]["properties"]["key"]["maxLength"])
        self.assertEqual([("sample", 1)], calls)
        self.assertEqual("Found it.", result.text)
        self.assertEqual(1, len(result.model.calls))

    async def test_direct_answer_uses_one_model_turn(self) -> None:
        result = await _ask(chat_turn("Direct answer."))

        self.assertEqual("Direct answer.", result.text)
        self.assertEqual(["chat_reply"], result.model.features)
        self.assertEqual([], result.tools.calls)
        self.assertEqual(set(READ_ONLY_TOOL_NAMES), result.exposed_tools())
        self.assertEqual("unknown", result.metrics["active_chat_provider"])
        self.assertEqual(120, result.metrics["agent_total_tokens"])
        self.assertIn('"name": "web"', str(result.metrics["_diagnostic_tool_schemas_json"]))
        self.assertIn('"role": "user"', str(result.metrics["_diagnostic_agent_messages_json"]))

    async def test_model_cannot_omit_server_validated_action_card(self) -> None:
        now = datetime.now(timezone.utc)
        proposal = ActionProposal(
            "act_exact123", ActionKind.SEND_CHANNEL_MESSAGE, ChannelMessageAction(123, "exact payload"),
            7, 4, 1, 12, now, now + timedelta(minutes=5),
        )

        def respond(call):
            if call.name == "market_report":
                return reply_to(call, "internal price", receipt="ACME $100", terminal=True)
            return reply_to(call, "not the real preview", proposal=proposal)

        for final in (chat_turn("Done. I already sent something else."),
                      _uses(tool_call("prices", "market_report"))):
            with self.subTest(terminal=bool(final.tool_calls)):
                result = await _ask(
                    _uses(tool_call("proposal", "send_msg", '{"channel":"123","message":"exact payload"}')), final,
                    request_text="Please post this update.", guild_id=7, run_tools=RecordingTools(respond),
                    quiet=True,
                )
                self.assertNotIn("already sent", result.text)
                self.assertIn("Server-validated pending action", result.text)
                self.assertIn(render_action_proposal_card(proposal), result.text)
                self.assertEqual(len(result.model.calls), 2)
                if final.tool_calls:
                    self.assertIn("ACME $100", result.text)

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
                result = await _ask(chat_turn(answer), request_text=request)

                self.assertEqual(answer, result.text)
                self.assertEqual(effort, result.model.calls[0]["reasoning_effort_override"])
                for key, value in expected_metrics.items():
                    self.assertEqual(value, result.metrics[key], key)
                if read_only_exposure:
                    self.assertEqual(set(READ_ONLY_TOOL_NAMES), result.exposed_tools())
                    self.assertEqual([], result.tools.calls)

    async def test_answer_profiles_can_route_to_dedicated_models(self) -> None:
        quick = await _ask(
            chat_turn("Fast answer."), request_text="quick: Explain recursion.",
            settings={"openai_quick_model": "fast-model"}, quiet=True,
        )
        deep = await _ask(
            chat_turn("Rigorous answer."), request_text="deep: Compare multiple independent sources.",
            settings={"openai_deep_model": "rigorous-model"}, quiet=True,
        )

        self.assertEqual("fast-model", quick.model.calls[0]["model"])
        self.assertEqual("rigorous-model", deep.model.calls[0]["model"])

    async def test_model_chosen_tool_results_return_to_main_loop(self) -> None:
        cases = (
            _LoopCase("web_result_returns_to_same_loop",
                      (_uses(_web("call_1", "latest earnings")), chat_turn("Grounded answer.")),
                      queries=["latest earnings"], temperatures=[0.7, 0.4]),
            _LoopCase("explicit_ticker_uses_quote",
                      (_uses(tool_call("call_1", "quote", '{"symbol":"SPCX"}')),
                       chat_turn("SPCX is the current SpaceX listing.")),
                      request_text="Check $SPCX ticker", tool_names=["quote"]),
            _LoopCase("dividend_history_uses_annual_performance",
                      (_uses(tool_call("call_1", "annual_perf", '{"symbols":["JEPI","SPX"],"start_year":2020}')),
                       chat_turn("Grounded JEPI comparison.")),
                      request_text="Give me divident and underlying change percentage by year for JEPI. "
                                   "Compare it with SPX.",
                      tool_names=["annual_perf"]),
            _LoopCase("materially_different_followup_search_allowed",
                      (_uses(_web("call_1", "NVIDIA earnings")), _uses(_web("call_2", "AMD earnings")),
                       chat_turn("Comparison.")),
                      queries=["NVIDIA earnings", "AMD earnings"]),
            _LoopCase("multiple_tools_in_one_turn_execute_together",
                      (_uses(_web("call_1", "latest NVDA news"), tool_call("call_2", "quote", '{"symbol":"NVDA"}')),
                       chat_turn("Combined answer.")),
                      request_text="latest NVDA stock price and news", tool_names=["web", "quote"]),
        )
        for case in cases:
            with self.subTest(case.name):
                result = await _ask(*case.turns, request_text=case.request_text, quiet=True)

                self.assertEqual(case.turns[-1].text, result.text)
                self.assertEqual(["chat_reply"] * len(case.turns), result.model.features)
                if case.tool_names is not None:
                    self.assertEqual(case.tool_names, result.tools.names)
                if case.queries is not None:
                    self.assertEqual(case.queries, _queries(result.tools))
                if case.temperatures is not None:
                    self.assertEqual(case.temperatures, [call["temperature"] for call in result.model.calls])

    async def test_per_run_tool_runner_override_is_used(self) -> None:
        benchmark_tools = RecordingTools(_internal_evidence)

        result = await _ask(
            _uses(tool_call("call_1", "channel_ctx", '{"mode":"raw"}')), chat_turn("Context summary."),
            request_text="Summarize older channel context.", guild_id=1, run_tools=benchmark_tools, quiet=True,
        )

        self.assertEqual("Context summary.", result.text)
        self.assertEqual([], result.tools.calls)
        self.assertEqual(["channel_ctx"], benchmark_tools.names)

    async def test_ordinary_prose_and_requested_formats_are_not_intercepted_by_keywords(self):
        raw = '{"answer":"green","caveat":"volatile"}'
        for prompt, answer in (
            ("what's NVDA now?", "Which session do you mean?"),
            ("stocks", "AMD and NVDA are on that list."),
            ("as an object", raw),
            ("Return JSON", raw),
        ):
            with self.subTest(prompt=prompt):
                result = await _ask(chat_turn(answer), request_text=prompt)
                self.assertEqual((answer, ["chat_reply"], []), (result.text, result.model.features, result.tools.calls))

    async def test_model_can_finish_from_web_evidence_without_a_forced_quote(self) -> None:
        result = await _ask(
            _uses(_web("call_1", "SpaceX current stock ticker price")),
            chat_turn("The listing is SPCX. I couldn't verify a live price."),
            request_text="What's the current price of SpaceX?",
        )
        self.assertEqual(["web"], result.tools.names)
        self.assertEqual(["chat_reply"] * 2, result.model.features)
        self.assertEqual(0, result.metrics["agent_correction_count"])

    async def test_voluntary_quote_after_search_still_enforces_cited_evidence(self) -> None:
        evidence_id = _official_evidence_id()
        tools = RecordingTools(_official_report)

        result = await _ask(
            _uses(_web("call_1", "SpaceX ticker")),
            _uses(tool_call("call_2", "quote", '{"symbol":"SPCX"}')),
            chat_turn("SPCX is $201.80. https://invented.example/report"),
            chat_turn(f"SPCX is $201.80. [{evidence_id}]"),
            request_text="What's the current price of SpaceX?", run_tools=tools, evidence_mode=EvidenceMode.CITED,
        )

        self.assertNotIn("invented.example", result.text)
        self.assertIn(evidence_id, result.text)
        self.assertEqual(["web", "quote"], tools.names)
        self.assertEqual(1, result.metrics["evidence_repair_count"])
        self.assertEqual(1, result.metrics["agent_correction_count"])
        self.assertEqual("answer_repair", result.metrics["agent_correction_categories"])
        self.assertEqual(["chat_reply"] * 4, result.model.features)
        self.assertEqual(
            ["answer_repair"], result.telemetry.runs[0].steps[-1].details["correction_categories"],
        )

    async def test_dividend_history_extracts_source_before_final_answer(self) -> None:
        tools = RecordingTools(lambda call: reply_to(
            call,
            "Annual report: https://example.com/jepi-annual-report" if call.name == "web"
            else "Extracted exact annual distribution and NAV data.",
        ))

        result = await _ask(
            _uses(tool_call("call_1", "annual_perf", '{"symbols":["JEPI","SPX"],"start_year":2020}')),
            _uses(_web("call_2", "JEPI annual returns")),
            _uses(tool_call(
                "call_3", "url_extract",
                '{"url":"https://example.com/jepi-annual-report","query":"annual distributions"}',
            )),
            chat_turn("Source-grounded comparison."),
            request_text="Give me dividend and underlying change percentage by year for JEPI versus SPX.",
            run_tools=tools, quiet=True,
        )

        self.assertEqual("Source-grounded comparison.", result.text)
        self.assertEqual(["annual_perf", "web", "url_extract"], tools.names)
        self.assertEqual(["chat_reply"] * 4, result.model.features)

    async def test_researched_answer_repairs_citations_and_lists_observed_source(self) -> None:
        evidence_id = _official_evidence_id()

        result = await _ask(
            _uses(_web("call_1", "official results")),
            chat_turn("Claim from https://invented.example/report."),
            chat_turn(f"The official result supports the claim. [{evidence_id}]"),
            request_text="Verify the latest official results with sources.",
            run_tools=RecordingTools(_official_report), evidence_mode=EvidenceMode.CITED,
        )

        self.assertNotIn("invented.example", result.text)
        self.assertIn(evidence_id, result.text)
        self.assertIn("Sources:", result.text)
        self.assertIn("https://example.com/report", result.text)
        self.assertEqual(1, result.metrics["evidence_repair_count"])
        self.assertEqual(["chat_reply"] * 3, result.model.features)

    async def test_exact_duplicate_is_skipped_then_model_answers(self) -> None:
        result = await _ask(
            _uses(_web("call_1", "NVIDIA earnings")),
            _uses(_web("call_2", "NVIDIA earnings")),
            chat_turn("Answer from the first result."),
        )

        self.assertEqual("Answer from the first result.", result.text)
        self.assertEqual(1, len(result.tools.calls))
        self.assertEqual(1, result.metrics["duplicate_tool_call_count"])
        self.assertEqual("duplicate_tool", result.metrics["agent_correction_categories"])

    async def test_channel_context_is_limited_to_one_bounded_read(self) -> None:
        result = await _ask(
            _uses(tool_call("call_1", "channel_ctx", '{"mode":"summary"}')),
            _uses(tool_call("call_2", "channel_ctx", '{"mode":"raw"}')),
            chat_turn("Answer from the supplied context."),
            guild_id=1,
        )

        self.assertEqual("Answer from the supplied context.", result.text)
        self.assertEqual(["channel_ctx"], result.tools.names)
        self.assertEqual(1, result.metrics["repeated_channel_context_call_count"])

    async def test_empty_turn_gets_one_corrective_retry(self) -> None:
        result = await _ask(chat_turn(), chat_turn("Recovered."))

        self.assertEqual("Recovered.", result.text)
        self.assertEqual(["chat_reply", "chat_reply"], result.model.features)
        self.assertEqual("empty_turn", result.metrics["agent_correction_categories"])

    async def test_malformed_tool_call_returns_structured_error_then_model_answers(self) -> None:
        malformed = RecordingTools(lambda call: reply_to(
            call, "Tool call failed because the query argument was missing or invalid.", ToolStatus.ERROR,
        ))

        result = await _ask(
            _uses(tool_call("call_1", "web", "{not-json")), chat_turn("I could not run that malformed search."),
            tools=malformed, quiet=True,
        )

        self.assertEqual("I could not run that malformed search.", result.text)
        self.assertEqual(["chat_reply", "chat_reply"], result.model.features)
        self.assertEqual(ToolStatus.ERROR, malformed.outcomes[0].result.status)
        self.assertIn("missing or invalid", str(result.model.calls[1]["messages"][-1]["content"]))

    async def test_provider_failure_gets_one_tools_disabled_final_call(self) -> None:
        result = await _ask(RuntimeError("provider unavailable"), chat_turn("Recovered without tools."))

        self.assertEqual("Recovered without tools.", result.text)
        self.assertEqual(["chat_reply", "chat_reply_final"], result.model.features)
        self.assertIsNone(result.model.calls[-1]["tools"])
        self.assertEqual(15, result.model.calls[-1]["request_timeout_seconds"])
        self.assertEqual(1, result.metrics["agent_provider_error_count"])
        records = result.telemetry.runs[0].steps
        self.assertEqual("error", records[0].status)
        self.assertEqual("provider_error", records[-1].stop_reason)

    async def test_unexposed_action_tool_is_rejected_without_execution(self) -> None:
        result = await _ask(
            _uses(tool_call("call_1", "send_msg", '{"channel":"general","message":"hi"}')),
            chat_turn("I did not send anything."),
        )

        self.assertEqual("I did not send anything.", result.text)
        self.assertEqual([], result.tools.calls)
        self.assertEqual(1, result.metrics["unauthorized_tool_call_count"])

    async def test_budget_exhaustion_gets_one_tools_disabled_final_call(self) -> None:
        result = await _ask(
            _uses(_web("call_1", "one")), chat_turn("Final from existing evidence."),
            budget=AgentBudget(max_model_turns=1, max_tool_calls=4), quiet=True,
        )

        self.assertEqual("Final from existing evidence.", result.text)
        self.assertEqual(["chat_reply", "chat_reply_final"], result.model.features)
        self.assertIsNone(result.model.calls[-1]["tools"])
        self.assertEqual(1, len(result.tools.calls))

    async def test_tool_batch_timeout_resolves_call_before_finalization(self) -> None:
        initial_turn = _uses(_web("call_1", "one"))
        initial_turn.response_output_items = [
            {"type": "reasoning", "encrypted_content": "opaque-state"},
            {"type": "function_call", "call_id": "call_1", "name": "web", "arguments": '{"query":"one"}'},
        ]

        result = await _ask(
            initial_turn, chat_turn("Final from the remaining context."),
            budget=AgentBudget(max_model_turns=1, max_tool_calls=4), run_tools=RecordingTools(_time_out),
        )

        self.assertEqual("Final from the remaining context.", result.text)
        self.assertEqual(["chat_reply", "chat_reply_final"], result.model.features)
        tool_results = result.tool_messages(-1)
        self.assertEqual(["call_1"], [message["tool_call_id"] for message in tool_results])
        self.assertIn("timed out", str(tool_results[0]["content"]))
        self.assertEqual(1, result.metrics["missing_tool_outcome_count"])

    async def test_partial_tool_batch_synthesizes_only_missing_results(self) -> None:
        first_only = RecordingTools(
            lambda call: reply_to(call, f"Result for {call.arguments}") if call.id == "call_1" else None,
        )

        result = await _ask(
            _uses(_web("call_1", "one"), tool_call("call_2", "quote", '{"symbol":"NVDA"}')),
            chat_turn("Answer from partial evidence."),
            request_text="latest NVDA quote and news", run_tools=first_only,
        )

        self.assertEqual("Answer from partial evidence.", result.text)
        tool_results = result.tool_messages(1)
        self.assertEqual(["call_1", "call_2"], [message["tool_call_id"] for message in tool_results])
        self.assertIn("Result for", str(tool_results[0]["content"]))
        self.assertIn("returned no result", str(tool_results[1]["content"]))
        self.assertEqual(1, result.metrics["tool_call_count"])
        self.assertEqual(1, result.metrics["missing_tool_outcome_count"])

    async def test_failed_final_pass_records_failure_reason(self) -> None:
        # (name, final-pass turn, expected metrics, expected error substring or None)
        cases = (
            ("empty_final", chat_turn(),
             {"chat_empty_final_count": 1, "chat_final_failure_count": 1, "chat_final_failure_reason": "empty"},
             None),
            ("echoed_private_packet", chat_turn("Visible memory matches follow. private"),
             {"chat_final_failure_count": 1, "chat_final_failure_reason": "raw_output"}, None),
            ("provider_error_final", RuntimeError("provider unavailable"),
             {"chat_final_failure_count": 1, "chat_final_failure_reason": "provider_error"},
             "RuntimeError: provider unavailable"),
        )
        for name, final, expected_metrics, error_text in cases:
            with self.subTest(name):
                result = await _ask(
                    _uses(_web("call_1", "one")), final, budget=AgentBudget(max_model_turns=1, max_tool_calls=4),
                )

                self.assertEqual("Result for this search", result.text)
                self.assertEqual(["chat_reply", "chat_reply_final"], result.model.features)
                for key, value in expected_metrics.items():
                    self.assertEqual(value, result.metrics[key], key)
                if error_text is not None:
                    self.assertIn(error_text, str(result.metrics["chat_final_failure_error"]))

    async def test_length_limited_answer_continues_at_most_once(self) -> None:
        initial_turn = chat_turn("First half:", finish_reason="length")
        initial_turn.response_output_items = [
            {"type": "reasoning", "encrypted_content": "opaque-state"},
            {"type": "message", "content": [{"type": "output_text", "text": "First half:"}]},
        ]

        result = await _ask(initial_turn, chat_turn("second half", finish_reason="length"), quiet=True)

        self.assertEqual("First half:\nsecond half", result.text)
        self.assertEqual(["chat_reply", "chat_reply_continuation"], result.model.features)
        continuation_assistant = result.model.calls[1]["messages"][-2]
        self.assertEqual(initial_turn.response_output_items, continuation_assistant["responses_output_items"])

    async def test_failed_optional_continuation_keeps_usable_answer(self) -> None:
        result = await _ask(chat_turn("First half:", finish_reason="length"), RuntimeError("provider unavailable"))

        self.assertEqual("First half:", result.text)
        self.assertEqual(1, result.metrics["chat_continuation_failure_count"])
        self.assertEqual(["chat_reply", "chat_reply_continuation"], result.model.features)

    async def test_output_token_budgets_per_turn_kind(self) -> None:
        cases = (
            _BudgetCase("reply_and_continuation_use_separate_budgets",
                        (chat_turn("First half:", finish_reason="length"), chat_turn("second half")),
                        [1200, 700], max_completion_tokens=1200),
            _BudgetCase("post_tool_answer_has_more_headroom",
                        (_uses(_web("call_1", "latest earnings")), chat_turn("Grounded answer.")), [700, 1400]),
            _BudgetCase("quick_profile_caps_each_budget",
                        (_uses(_web("call_1", "joke origin")), chat_turn("A short answer.")), [700, 1200],
                        max_completion_tokens=4096, request_text="quick: Tell me a joke",
                        metrics={"answer_reply_token_budget": 700, "answer_tool_followup_token_budget": 1200,
                                 "answer_final_token_budget": 1400, "answer_continuation_token_budget": 500}),
            _BudgetCase("deep_responses_reserve_hidden_reasoning", (chat_turn("Deep answer."),), [4096],
                        provider="openai", request_text="deep: Compare multiple independent sources.",
                        chat_model="gpt-5.6-luna", first_only=True),
        )
        for case in cases:
            with self.subTest(case.name):
                model = ScriptedModel(*case.turns)
                if case.provider is not None:
                    model.provider_capabilities = SimpleNamespace(name=case.provider)

                result = await _ask(
                    model=model, request_text=case.request_text, chat_model=case.chat_model,
                    settings={"max_completion_tokens": case.max_completion_tokens}, quiet=not case.metrics,
                )

                budgets = [call["max_tokens"] for call in model.calls]
                self.assertEqual(case.expected, budgets[:1] if case.first_only else budgets)
                for key, value in case.metrics.items():
                    self.assertEqual(value, result.metrics[key], key)

    async def test_spurious_length_status_does_not_continue_complete_short_answer(self) -> None:
        result = await _ask(chat_turn("A complete short answer.", finish_reason="length"), quiet=True)

        self.assertEqual("A complete short answer.", result.text)
        self.assertEqual(["chat_reply"], result.model.features)

    async def test_run_telemetry_is_correlated_and_flushed_once(self) -> None:
        result = await _ask(_uses(_web("call_1", "latest earnings")), chat_turn("Grounded answer."))

        self.assertEqual(1, len(result.telemetry.runs))
        run = result.telemetry.runs[0]
        self.assertTrue(run.run_id)
        self.assertEqual(["model", "tools", "model", "done"], [str(record.state) for record in run.steps])
        self.assertEqual([1, 2, 3, 4], [record.step_index for record in run.steps])
        self.assertEqual("web", run.steps[1].tool_name)
        self.assertEqual(64, len(run.steps[1].argument_hash))
        self.assertEqual("final_text", run.steps[-1].stop_reason)

    async def test_request_arrival_timestamp_starts_agent_deadline(self) -> None:
        request_started_at = time.perf_counter() - 1

        result = await _ask(
            chat_turn("Should not be called."),
            budget=AgentBudget(total_timeout_seconds=0.1, finalization_reserve_seconds=0),
            request_started_at=request_started_at,
        )

        self.assertEqual([], result.model.calls)
        self.assertGreaterEqual(result.telemetry.runs[0].latency_ms, 1000)
        self.assertEqual(StopReason.DEADLINE, result.telemetry.runs[0].stop_reason)

    async def test_deadline_stops_work_and_records_deadline_reason(self) -> None:
        slow = ScriptedModel(chat_turn("too late"), chat_turn("too late"), delay_seconds=0.05)

        result = await _ask(
            model=slow,
            budget=AgentBudget(max_model_turns=2, total_timeout_seconds=0.02, finalization_reserve_seconds=0.005),
        )

        self.assertIn("couldn't generate a clean reply", result.text)
        self.assertEqual("deadline", result.telemetry.runs[0].steps[-1].stop_reason)

    async def test_model_request_timeout_is_bounded_by_provider_limit_and_work_budget(self) -> None:
        # (name, total timeout, finalization reserve, exact timeout or None, exclusive min, inclusive max)
        cases = (
            ("long_budget_keeps_provider_limit", 45, 8, 30.0, None, None),
            ("short_budget_does_not_expand_to_provider_limit", 10, 8, None, 0, 2.0),
        )
        for name, total, reserve, exact, lower, upper in cases:
            with self.subTest(name):
                result = await _ask(
                    chat_turn("simple answer"),
                    budget=AgentBudget(total_timeout_seconds=total, finalization_reserve_seconds=reserve), quiet=True,
                )

                request_timeout = float(result.model.calls[0]["request_timeout_seconds"])
                if exact is not None:
                    self.assertEqual("simple answer", result.text)
                    self.assertEqual(exact, request_timeout)
                    self.assertEqual(0, result.model.calls[0]["request_max_retries"])
                else:
                    self.assertGreater(request_timeout, lower)
                    self.assertLessEqual(request_timeout, upper)


def _plan_value(plan: object, path: str) -> object:
    if path.endswith("[0]"):
        return attrgetter(path[:-3])(plan)[0]
    return attrgetter(path)(plan)


if __name__ == "__main__":
    unittest.main()
