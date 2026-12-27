import unittest

from nycti.agent_trace import render_trace
from nycti.prompts import format_available_tool_guidance
from nycti.chat.contracts import AgentStep
from nycti.chat.run_state import AgentRun
from nycti.chat.orchestrator_support import (
    extract_ticker_candidates,
    quote_verification_prompt_for_price_answer,
)
from nycti.chat.contracts import AnswerProfile
from nycti.chat.tool_eligibility import (
    READ_ONLY_TOOL_NAMES,
    select_answer_plan,
)
from inspect import iscoroutinefunction, signature
from nycti.chat.tools.registry import TOOL_SPECS, build_chat_tools

GUILD_TOOL_NAMES = {"reminder", "report_issue", "send_msg", "watchlist", "market_watch", "profile_update"}


class AgentTraceTests(unittest.TestCase):
    def test_agent_trace_renders_compact_spans(self) -> None:
        metrics = {}
        run = AgentRun(messages=[], metrics=metrics)
        run.add_step_record(state=AgentStep.MODEL, feature="chat_reply_provider_attempt", latency_ms=80, status="ok")
        run.add_step_record(state=AgentStep.MODEL, feature="chat_reply", active_model="cheap",
                            latency_ms=123, status="ok", total_tokens=42)
        rendered = render_trace(run.step_records, run.outcomes)
        self.assertIn("chat_turn: 123ms", rendered)
        self.assertIn("model=cheap", rendered)
        self.assertNotIn("provider_attempt", rendered)
        self.assertEqual(123, metrics["chat_llm_ms"])
        self.assertEqual(42, metrics["chat_total_tokens"])
        self.assertEqual(1, metrics["provider_attempt_count"])


class ToolRegistryTests(unittest.TestCase):
    def test_all_chat_tools_are_registered(self) -> None:
        names = {
            tool["function"]["name"]
            for tool in build_chat_tools()
            if isinstance(tool.get("function"), dict)
        }

        self.assertEqual(names, set(TOOL_SPECS))

    def test_native_tool_names_avoid_provider_reserved_python_name(self) -> None:
        tools = {
            tool["function"]["name"]: tool["function"]
            for tool in build_chat_tools()
            if isinstance(tool.get("function"), dict)
        }

        self.assertIn("calc", tools)
        self.assertNotIn("python", tools)
        self.assertIn("numpy", tools["calc"]["description"])
        self.assertIn("networkx", tools["calc"]["description"])
        self.assertIn("unsafe", tools["calc"]["description"])

    def test_all_registered_handlers_accept_runtime_payload_and_context(self) -> None:
        for spec in TOOL_SPECS.values():
            self.assertTrue(iscoroutinefunction(spec.handler))
            signature(spec.handler).bind(object(), object(), object())

    def test_tool_promotion_policy_never_restricts_read_eligibility(self) -> None:
        prompts = {
            "latest price for NVDA and SPY": set(),
            "summarize https://example.com/press-release": {"url_extract"},
            "summarize this YouTube video https://youtu.be/dQw4w9WgXcQ": {
                "url_extract",
                "yt_transcript",
            },
            "do you think this plan is reasonable?": set(),
            "give me divident and underlying change percentage by year for jepi; compare with spx": set(),
            "summarize what happened in the channel earlier today": set(),
            "chip companies > $100b today": set(),
            "why are memory stocks down today?": set(),
            "what do you remember about my database preferences?": set(),
        }

        for prompt, expected in prompts.items():
            with self.subTest(prompt=prompt):
                eligible = select_answer_plan(
                    request_text=prompt,
                    guild_id=1,
                ).eligible_tool_names
                plan = select_answer_plan(request_text=prompt, guild_id=1)
                self.assertEqual(
                    set(READ_ONLY_TOOL_NAMES) | GUILD_TOOL_NAMES,
                    eligible,
                )
                self.assertEqual(expected, set(plan.promoted_tool_names))

    def test_action_proposal_tools_are_language_agnostic_and_guild_gated(self) -> None:
        ordinary = select_answer_plan(
            request_text="How was your day?",
            guild_id=1,
        ).eligible_tool_names
        direct_message = select_answer_plan(
            request_text="Remind me tomorrow",
            guild_id=None,
        ).eligible_tool_names

        self.assertTrue(GUILD_TOOL_NAMES.issubset(ordinary))
        self.assertTrue(GUILD_TOOL_NAMES.isdisjoint(direct_message))

    def test_answer_plan_does_not_promote_from_context_or_irrelevant_cues(self) -> None:
        # (case name, request text, context text or None when omitted)
        cases = (
            (
                "ambiguous_callback_not_regex_routed_from_context",
                "finish",
                "MemberB: stocks\nNycti: Which stocks should I check?",
            ),
            ("quick_social_reply_ignores_old_grounding_hints", "thanks", "Nycti: NVDA stock is up today."),
            ("empty_context_sentinel_does_not_promote_web", "Give him one playful line.", "(no recent context)"),
            ("explicit_ticker_stock_now_omits_url_promotion", "ACME stock now?", None),
        )
        for name, request_text, context_text in cases:
            with self.subTest(case=name):
                options = {} if context_text is None else {"context_text": context_text}
                plan = select_answer_plan(request_text=request_text, guild_id=1, **options)

                self.assertEqual((), plan.promoted_tool_names)

    def test_fixed_instructions_travel_with_the_tool_not_every_user_message(self):
        rules = {
            "report_issue": ("immediately previous", "Only the current request", "bad bot", "generic continuations"),
            "channel_ctx": ("at most once", "human messages", "not independent verification", "clarification"),
            "memory_search": ("supplied context", "public facts"),
            "web": ("official", "topic=finance", "same-session", "local-language", "missing or conflicting"),
            "quote": ("USD/JPY", "BASE/QUOTE", "never invent a symbol", "disjoint parallel calls",
                      "failed symbols once", "market cap and shares outstanding", "people, not tickers"),
            "market_report": ("strict sessions", "unavailable rows", "not globally", "render automatically"),
            "watchlist": ("Only a successful receipt", "exact list", "finish=false"),
        }
        for name, phrases in rules.items():
            with self.subTest(name):
                schemas = build_chat_tools({name})
                self.assertEqual([name], [s["function"]["name"] for s in schemas])
                guidance = format_available_tool_guidance(available_tool_names={name})
                for phrase in phrases:
                    self.assertIn(phrase, schemas[0]["function"]["description"])
                    self.assertNotIn(phrase, guidance)

    def test_only_request_specific_scope_and_promotions_change_guidance(self):
        symbols = ("NVDA", "AMD", "MU", "SNDK")
        def render(names, **options):
            return format_available_tool_guidance(available_tool_names=set(names), **options)

        base = render(READ_ONLY_TOOL_NAMES)
        self.assertLess(len(base), 300)
        self.assertEqual(base, render({"calc"}, market_watchlist_symbols=symbols, promoted_tool_names=("web",)))
        self.assertEqual(base, render(TOOL_SPECS))
        hints = render({"web"}, promoted_tool_names=("quote", "web"), answer_profile=AnswerProfile.DEEP)
        self.assertIn("nonbinding hint): web", hints)
        self.assertNotIn("quote", hints)
        self.assertIn("not a required tool sequence", hints)
        for tool in ("market_report", "quote"):
            scoped = render({tool}, market_watchlist_symbols=symbols, required_quote_symbols=symbols)
            self.assertIn("complete active watchlist: NVDA, AMD, MU, SNDK", scoped)
            self.assertEqual(1, scoped.count("SNDK"))
            self.assertIn("unavailable", scoped)
            self.assertLess(len(scoped), 400)

    def test_quote_recovery_covers_terse_stock_now_without_affecting_earnings(self) -> None:
        prompt = quote_verification_prompt_for_price_answer(
            request_text="ACME stock now?",
            answer_text='I cannot verify a current listing for "ACME".',
            available_tool_names={"quote", "web"},
            used_tool_names={"web"},
        )

        self.assertIsNotNone(prompt)
        self.assertIn("ACME", str(prompt))

        earnings = quote_verification_prompt_for_price_answer(
            request_text="Compare NVIDIA and AMD latest earnings and guidance.",
            answer_text="NVDA and AMD both reported results.",
            available_tool_names={"quote", "web"},
            used_tool_names={"web"},
        )
        self.assertIsNone(earnings)

    def test_quote_recovery_resolves_company_name_before_guessing_ticker(self) -> None:
        prompt = quote_verification_prompt_for_price_answer(
            request_text="What's the current price of Example Rocket Company?",
            answer_text="I found conflicting reports about whether it has a public listing.",
            available_tool_names={"quote", "web"},
            used_tool_names={"web"},
        )

        self.assertIsNotNone(prompt)
        self.assertIn("exact public ticker is still unverified", str(prompt))
        self.assertIn("Do not uppercase the company name", str(prompt))

    def test_quote_recovery_treats_terse_market_callback_as_current_quote(self) -> None:
        prompt = quote_verification_prompt_for_price_answer(
            request_text="SANDISKK",
            request_context_text="MemberC: how are storage stocks doing today?",
            answer_text="SNDK. SanDisk supremacy.",
            available_tool_names={"quote", "web"},
            used_tool_names=set(),
            market_watchlist_symbols=("NVDA", "MU", "SNDK"),
        )

        self.assertIsNotNone(prompt)
        self.assertIn("SNDK", str(prompt))

    def test_ticker_candidates_ignore_evidence_ids_and_uppercase_company_names(self) -> None:
        self.assertEqual(
            ("SPCX",),
            extract_ticker_candidates("[E-17] [E-ABC] [S2] Space company now trades as SPCX."),
        )
        self.assertEqual((), extract_ticker_candidates("The provider returned SPACEX and [E-]."))


if __name__ == "__main__":
    unittest.main()
