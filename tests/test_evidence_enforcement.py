from __future__ import annotations

from types import SimpleNamespace
import unittest

from nycti.chat.evidence import build_evidence_ledger
from nycti.chat.evidence_enforcement import (
    append_evidence_guidance,
    prepare_answer_for_delivery,
    request_answer_repair,
)
from nycti.chat.run_state import (
    AgentBudget,
    AgentRun,
    AnswerPlan,
    AnswerProfile,
    CorrectionKind,
    EvidenceMode,
    ToolOutcome,
    ToolStatus,
)
from nycti.chat.tool_fallback import fallback_tool_result


class EvidenceEnforcementTests(unittest.TestCase):
    def test_quote_and_citation_defects_share_one_repair_turn(self) -> None:
        run = _run()
        metrics = {}
        draft = _turn("ACME is up. https://invented.example/report")
        self.assertTrue(request_answer_repair(
            run, draft, metrics=metrics, required_quote_symbols=("ACME", "OTHER"),
            available_tool_names={"quote"}, quote_verification_prompt="Verify the current quote.",
        ))
        guidance = str(run.messages[-1]["content"])
        self.assertIn("ACME, OTHER", guidance)
        self.assertIn("Verify the current quote", guidance)
        self.assertIn("URLs absent from tool provenance", guidance)
        self.assertEqual(1, run.corrections)
        self.assertFalse(request_answer_repair(run, draft, metrics=metrics))
        self.assertEqual(1, metrics["answer_repair_count"])

    def test_guidance_exposes_stable_ids_and_only_observed_urls(self) -> None:
        run = _run()

        append_evidence_guidance(run, metrics=None)
        message_count = len(run.messages)
        append_evidence_guidance(run, metrics=None)

        evidence_id = build_evidence_ledger(run.outcomes).items[0].evidence_id
        guidance = str(run.messages[-1]["content"])
        self.assertIn(evidence_id, guidance)
        self.assertIn("https://example.com/report", guidance)
        self.assertIn("never invent or alter", guidance)
        self.assertIn("if the successful results cover the request, answer now", guidance)
        self.assertEqual(message_count, len(run.messages))

    def test_guidance_covers_sources_in_one_compact_refreshable_block(self) -> None:
        run = _run()
        run.outcomes = [
            ToolOutcome(
                call_id="broad",
                tool_name="deep_research",
                arguments='{"question":"many sources"}',
                status=ToolStatus.OK,
                content=("Detailed bounded evidence. " * 40) + url,
                provenance=(url,),
            )
            for url in (f"https://example.com/reports/{index}/" + ("x" * 80) for index in range(24))
        ]

        append_evidence_guidance(run, metrics=None)

        all_ids = set(build_evidence_ledger(run.outcomes).evidence_ids)
        first_message = str(run.messages[-1]["content"])
        self.assertTrue(all(evidence_id in first_message for evidence_id in all_ids))
        self.assertLessEqual(len(build_evidence_ledger(run.outcomes).render_model_guidance()), 6000)
        for _ in range(3):
            append_evidence_guidance(run, metrics=None)
        self.assertEqual(2, len(run.messages))
        self.assertEqual(first_message, str(run.messages[-1]["content"]))

    def test_precise_refresh_of_guided_source_is_sent_once(self) -> None:
        run = _run()
        shared_url = "https://example.com/report"
        run.outcomes = [
            ToolOutcome(
                call_id="broad",
                tool_name="deep_research",
                arguments='{"question":"research"}',
                status=ToolStatus.OK,
                content="Broad summary.",
                provenance=(shared_url, "https://example.com/secondary"),
            )
        ]
        append_evidence_guidance(run, metrics=None)
        evidence_id = build_evidence_ledger(run.outcomes).items[0].evidence_id
        original_message_count = len(run.messages)

        run.outcomes.append(
            ToolOutcome(
                call_id="precise",
                tool_name="url_extract",
                arguments='{"url":"https://example.com/report"}',
                status=ToolStatus.OK,
                content="The exact report contains richer verified evidence.",
                provenance=(shared_url,),
            )
        )
        append_evidence_guidance(run, metrics=None)

        self.assertEqual(original_message_count, len(run.messages))
        refreshed_message = str(run.messages[-1]["content"])
        self.assertIn(evidence_id, refreshed_message)
        self.assertIn("richer verified evidence", refreshed_message)

        append_evidence_guidance(run, metrics=None)
        self.assertEqual(original_message_count, len(run.messages))

    def test_routing_guidance_cases(self) -> None:
        # (name, fresh-run factory, request_text or None, required phrases, forbidden phrases)
        price_request = "What's the current price of SpaceX?"
        cases = (
            ("composite_and_annual_results_self_contained", _composite_annual_run, None,
             ("answer immediately from that result", "Do not call web or url_extract merely to recheck",
              "specific user-requested fact is absent", "annual_perf is sufficient"), ()),
            ("current_price_web_result_routes_to_quote", _web_run_with_quote_eligible, price_request,
             ("call quote next", "Do not call url_extract", "For a remaining price or valuation requirement",
              "search-result URL is not a user-supplied page request"), ()),
            ("current_price_does_not_name_unavailable_quote", _web_run_without_quote, price_request,
             (), ("call quote next", "quote is the authoritative next step")),
            ("company_move_accepts_no_specific_catalyst", _company_move_run,
             "Why did Snowflake stock move today?",
             ("no specific event is itself useful evidence", "do not call web again just to manufacture",
              "wrong company/date"), ()),
            ("broad_quote_batch_prompts_synthesis", _broad_quote_batch_run, "Semiconductor sector today?",
             ("data for 8 instruments", "lead with the latest supported session",
              "Preserve an explicit historical/closing request", "neither is a rolling 24h return",
              "synthesize the snapshot now", "Do not call calc merely to rank"),
             ("returned live data",)),
            ("valuation_batch_blocks_headline_replacement", _valuation_batch_run,
             "What AAPL price would match NVDA's market cap?",
             ("market caps/share counts", "Availability does not imply identical timestamps",
              "answer now", "not intraday ranking headlines"), ()),
            ("overlapping_small_batches_do_not_inflate_coverage", _overlapping_batches_run, None,
             (), ("synthesize the snapshot now",)),
        )
        for name, make_run, request_text, present, absent in cases:
            with self.subTest(name):
                run = make_run()
                kwargs = {} if request_text is None else {"request_text": request_text}
                append_evidence_guidance(run, metrics=None, **kwargs)
                guidance = str(run.messages[-1]["content"])
                for phrase in present:
                    self.assertIn(phrase, guidance)
                for phrase in absent:
                    self.assertNotIn(phrase, guidance)

    def test_quote_coverage_repair_cases(self) -> None:
        required = ("NVDA", "AMD", "MU")
        complete = {"stock_quote_status": "ok"}
        # (name, outcomes or None to keep default, answer, repair kwargs, expected repaired,
        #  guidance phrases, expected metrics or None for metrics=None, expected correction kinds)
        cases = (
            ("complete_batch_requires_every_symbol",
             [_quote("quotes", '["NVDA","MU","AMD"]', "Three complete quotes.", complete)],
             "NVDA is up while AMD is down.", {"request_text": "Compare NVDA, MU, and AMD."}, True,
             ("MU", "Use the existing quote evidence"), {"quote_coverage_correction_count": 1}, None),
            ("watchlist_forces_missing_quote_calls", None, "AMD is up today.",
             {"required_quote_symbols": required, "available_tool_names": {"quote", "web"}}, True,
             ("NVDA, AMD, MU", "Quote only the missing required symbols"),
             {"watchlist_quote_correction_count": 1}, {CorrectionKind.ANSWER_REPAIR}),
            ("watchlist_coverage_uses_typed_required_symbols",
             [_quote("quotes", '["NVDA","AMD","MU"]', "Three complete quotes.", complete)],
             "AMD and MU are up.",
             {"request_text": "hows stock i care", "required_quote_symbols": required}, True,
             ("NVDA",), None, None),
            ("partial_batch_does_not_claim_missing_results",
             [_quote("quotes", '["NVDA","UNKNOWN"]', "One quote and one failure.",
                     {"stock_quote_status": "mixed"})],
             "NVDA is up.", {"request_text": "Compare NVDA and UNKNOWN."}, False, (), None, None),
            ("dynamic_universe_does_not_require_every_candidate",
             [_quote("quotes", '["NVDA","MU","MCHP"]', "Three complete quotes.", complete)],
             "NVDA and MU are the large-cap names in this result.",
             {"request_text": "Report on semiconductor companies over $100B."}, False, (), None, None),
        )
        for name, outcomes, answer, kwargs, expected, phrases, expected_metrics, kinds in cases:
            with self.subTest(name):
                run = _run(external=False)
                if outcomes is not None:
                    run.outcomes = outcomes
                metrics: dict[str, int | str] | None = None if expected_metrics is None else {}
                repaired = request_answer_repair(run, _turn(answer), metrics=metrics, **kwargs)
                self.assertEqual(expected, bool(repaired))
                for phrase in phrases:
                    self.assertIn(phrase, str(run.messages[-1]["content"]))
                if kinds is not None:
                    self.assertEqual(kinds, run.correction_kinds)
                for key, value in (expected_metrics or {}).items():
                    self.assertEqual(value, metrics[key])  # type: ignore[index]

    def test_invalid_candidate_gets_one_bounded_repair(self) -> None:
        run = _run()
        metrics: dict[str, int | str] = {}
        turn = _turn("Claim with https://invented.example/report")

        requested = request_answer_repair(run, turn, metrics=metrics)

        self.assertTrue(requested)
        self.assertEqual(1, run.corrections)
        self.assertEqual({CorrectionKind.ANSWER_REPAIR}, run.correction_kinds)
        self.assertEqual(1, metrics["evidence_repair_count"])
        self.assertIn("URLs absent from tool provenance", str(run.messages[-1]["content"]))
        self.assertFalse(request_answer_repair(run, turn, metrics=metrics))
        self.assertEqual(1, run.corrections)

    def test_delivery_removes_untrusted_references_and_appends_canonical_sources(self) -> None:
        run = _run()
        metrics: dict[str, int | str] = {}
        evidence_id = build_evidence_ledger(run.outcomes).items[0].evidence_id

        answer = prepare_answer_for_delivery(
            run,
            (
                f"Supported claim [{evidence_id}]. See "
                "[made-up source](https://invented.example/report)."
            ),
            metrics=metrics,
        )

        self.assertNotIn("https://invented.example/report", answer)
        self.assertIn("made-up source (unverified link omitted)", answer)
        self.assertIn("Sources:", answer)
        self.assertIn("https://example.com/report", answer)
        self.assertEqual(1, metrics["evidence_sanitized_answer_count"])

    def test_known_source_url_is_not_duplicated(self) -> None:
        run = _run()

        answer = prepare_answer_for_delivery(
            run,
            "Supported by https://example.com/report.",
            metrics=None,
        )

        self.assertEqual(1, answer.count("https://example.com/report"))

    def test_deep_tool_only_answer_requires_and_lists_tool_evidence(self) -> None:
        run = _run(profile=AnswerProfile.DEEP, external=False)
        turn = _turn("The calculation is 42.")

        self.assertTrue(request_answer_repair(run, turn, metrics=None))
        evidence_id = build_evidence_ledger(run.outcomes).items[0].evidence_id
        delivered = prepare_answer_for_delivery(
            run,
            f"The calculation is 42. [{evidence_id}]",
            metrics=None,
        )

        self.assertIn("`calc` tool result", delivered)

    def test_internal_mode_grounds_without_repairing_or_displaying_sources(self) -> None:
        source_sections = (
            "Sources:\n- [report](https://example.com/report)",
            "### Sources:\n- [report](https://example.com/report)",
            "**Sources:**\n- [report](https://example.com/report)",
            "References\n- [report](https://example.com/report)",
            "_Source:_\n- [report](https://example.com/report)",
            "Sources: [report](https://example.com/report)",
            "**Sources:** [report](https://example.com/report)",
            "References: https://example.com/report",
        )
        for source_section in source_sections:
            with self.subTest(source_section=source_section):
                run = _run(evidence_mode=EvidenceMode.INTERNAL)
                append_evidence_guidance(run, metrics=None)
                evidence_id = build_evidence_ledger(run.outcomes).items[0].evidence_id

                self.assertIn("internal grounding only", str(run.messages[-1]["content"]))
                self.assertFalse(request_answer_repair(run, _turn("Supported claim."), metrics=None))
                delivered = prepare_answer_for_delivery(
                    run,
                    f"Supported claim [{evidence_id}](https://example.com/report).\n\n{source_section}",
                    metrics=None,
                )

                self.assertEqual("Supported claim.", delivered)
                self.assertNotIn(evidence_id, delivered)

    def test_generic_fallback_hides_sources_unless_cited_mode_requests_them(self) -> None:
        raw = "Deep evidence. URL: https://example.com/report\n- [Report](https://example.com/report)"

        internal = fallback_tool_result(raw)
        self.assertNotIn("https://example.com", internal)
        self.assertNotIn("[]()", internal)
        self.assertNotIn("URL:", internal)
        self.assertIn("Report", internal)
        self.assertIn("https://example.com", fallback_tool_result(raw, include_sources=True))

    def test_internal_mode_preserves_a_provenanced_inline_link(self) -> None:
        run = _run(evidence_mode=EvidenceMode.INTERNAL)

        delivered = prepare_answer_for_delivery(
            run,
            "Requested link: https://example.com/report",
            metrics=None,
        )

        self.assertIn("https://example.com/report", delivered)


def _run(
    *,
    profile: AnswerProfile = AnswerProfile.GROUNDED,
    external: bool = True,
    evidence_mode: EvidenceMode = EvidenceMode.CITED,
    eligible_tool_names: frozenset[str] = frozenset(),
) -> AgentRun:
    source = ("https://example.com/report",) if external else ()
    run = AgentRun(
        messages=[{"role": "user", "content": "Research this"}],
        budget=AgentBudget(max_corrections=1),
        answer_plan=AnswerPlan(
            profile=profile,
            eligible_tool_names=eligible_tool_names,
            budget=AgentBudget(),
        ),
        evidence_mode=evidence_mode,
    )
    run.outcomes.append(
        ToolOutcome(
            call_id="call-1",
            tool_name="web" if external else "calc",
            arguments='{"query":"example"}',
            status=ToolStatus.OK,
            content="The official report supports the claim.",
            provenance=source,
        )
    )
    return run


def _quote(call_id: str, symbols: str, content: str, metrics: dict[str, int | str]) -> ToolOutcome:
    return ToolOutcome(
        call_id=call_id,
        tool_name="quote",
        arguments=f'{{"symbols":{symbols}}}',
        status=ToolStatus.OK,
        content=content,
        metrics=dict(metrics),
    )


def _composite_annual_run() -> AgentRun:
    run = _run()
    run.outcomes = [
        ToolOutcome(call_id="deep", tool_name="deep_research", arguments='{"question":"compare"}',
                    status=ToolStatus.OK, content="Deep evidence."),
        ToolOutcome(call_id="annual", tool_name="annual_perf", arguments='{"symbols":["ALFA"]}',
                    status=ToolStatus.OK, content="Annual evidence."),
    ]
    return run


def _web_run_with_quote_eligible() -> AgentRun:
    run = _run(eligible_tool_names=frozenset({"quote"}))
    run.successful_tools.add("web")
    return run


def _web_run_without_quote() -> AgentRun:
    run = _run()
    run.successful_tools.add("web")
    return run


def _company_move_run() -> AgentRun:
    run = _run(external=True)
    run.outcomes.append(_quote("quote", '["SNOW"]', "SNOW closed down 3.5% in a broad risk-off session.",
                               {"stock_quote_success_symbol_count": 1}))
    return run


def _broad_quote_batch_run() -> AgentRun:
    run = _run(external=False)
    run.outcomes = [_quote("quotes", '["NVDA","TSM","AVGO","AMD","QCOM","TXN","MU","INTC"]',
                           "Eight current semiconductor quotes.", {"stock_quote_success_symbol_count": 8})]
    run.successful_tools.add("quote")
    return run


def _valuation_batch_run() -> AgentRun:
    run = _run(external=False)
    run.outcomes = [_quote("valuation-quotes", '["AAPL","NVDA"]',
                           "Two current quotes with market caps and share counts.",
                           {"stock_quote_success_symbol_count": 2, "stock_quote_valuation_symbol_count": 2})]
    run.successful_tools.add("quote")
    return run


def _overlapping_batches_run() -> AgentRun:
    run = _run(external=False)
    run.outcomes = [
        _quote(f"quotes-{index}", '["NVDA","TSM","AVGO","AMD","MU"]', f"Quote batch {index}.",
               {"stock_quote_success_symbol_count": 5})
        for index in range(2)
    ]
    run.successful_tools.add("quote")
    return run


def _turn(text: str) -> object:
    return SimpleNamespace(
        text=text,
        tool_calls=[],
        response_output_items=[],
    )


if __name__ == "__main__":
    unittest.main()
