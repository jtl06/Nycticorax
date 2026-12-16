from __future__ import annotations

import unittest

from tool_fakes import tool_outcome
from nycti.chat.evidence import EvidenceItem, EvidenceLedger, build_evidence_ledger
from nycti.chat.tool_io import ToolOutcome, ToolStatus
from nycti.chat.tools.schemas import (
    CREATE_REMINDER_TOOL_NAME,
    REPORT_RESPONSE_ISSUE_TOOL_NAME,
    SEND_CHANNEL_MESSAGE_TOOL_NAME,
)


class EvidenceLedgerTests(unittest.TestCase):
    def test_guidance_only_reports_tools_whose_sources_fit(self) -> None:
        ledger = EvidenceLedger(items=(
            EvidenceItem("E-1", "quote", "data", "price"),
            EvidenceItem("E-2", "web", "https://example.com/" + "a" * 500, "news", public=True),
        ))
        text, tools = ledger.guidance_with_tools(max_chars=350)
        self.assertEqual({"quote"}, tools)
        self.assertIn("[E-1]", text)
        self.assertNotIn("[E-2]", text)
        self.assertLessEqual(len(text), 350)

    def test_builds_bounded_ledger_from_successful_outcomes(self) -> None:
        outcomes = [
            _outcome(
                call_id="one",
                tool_name="web",
                content=(
                    "1. Official results\nhttps://example.com/results\n"
                    "Revenue increased by 20 percent."
                ),
                provenance=("https://example.com/results",),
            ),
            _outcome(
                call_id="bad",
                tool_name="web",
                status=ToolStatus.ERROR,
                content="Failed: https://bad.example/failure",
                provenance=("https://bad.example/failure",),
            ),
            _outcome(
                call_id="two",
                tool_name="url_extract",
                content="Second source content.",
                provenance=("https://example.org/report",),
            ),
        ]

        ledger = build_evidence_ledger(outcomes, max_items=1)

        self.assertEqual(1, len(ledger.items))
        item = ledger.items[0]
        self.assertRegex(item.evidence_id, r"^E-[A-F0-9]{10}$")
        self.assertEqual("web", item.tool_name)
        self.assertEqual("https://example.com/results", item.source)
        self.assertIn("Revenue increased", item.excerpt)

    def test_ids_are_stable_and_duplicate_sources_are_removed(self) -> None:
        first = _outcome(
            call_id="one",
            tool_name="web",
            content="Result A",
            provenance=("HTTPS://Example.com/report#section",),
        )
        duplicate = _outcome(
            call_id="two",
            tool_name="url_extract",
            content="Result B",
            provenance=("https://example.com/report",),
        )

        ledger = EvidenceLedger.from_outcomes([first, duplicate])
        rebuilt = EvidenceLedger.from_outcomes([first])

        self.assertEqual(1, len(ledger.items))
        self.assertEqual(rebuilt.items[0].evidence_id, ledger.items[0].evidence_id)
        self.assertEqual("url_extract", ledger.items[0].tool_name)
        self.assertEqual("https://example.com/report", ledger.items[0].source)

    def test_precise_later_extracts_are_not_crowded_out_by_broad_results(self) -> None:
        broad_urls = tuple(f"https://broad.example/{index}" for index in range(20))
        outcomes = [
            _outcome(
                call_id="deep",
                tool_name="deep_research",
                content="\n".join(broad_urls),
                provenance=broad_urls,
            ),
            _outcome(
                call_id="exact-one",
                tool_name="url_extract",
                content="Official release with complete evidence.",
                provenance=("https://official.example/release",),
            ),
            _outcome(
                call_id="exact-two",
                tool_name="url_extract",
                content="Official documentation with complete evidence.",
                provenance=("https://official.example/docs",),
            ),
        ]

        ledger = EvidenceLedger.from_outcomes(outcomes)

        self.assertEqual(22, len(ledger.items))
        self.assertTrue(set(broad_urls).issubset(ledger.provenance_urls))
        self.assertIn("https://official.example/release", ledger.provenance_urls)
        self.assertIn("https://official.example/docs", ledger.provenance_urls)
        self.assertEqual("url_extract", ledger.items[0].tool_name)
        self.assertEqual("url_extract", ledger.items[1].tool_name)

    def test_success_without_url_becomes_bounded_tool_evidence(self) -> None:
        outcome = _outcome(
            call_id="quote-1",
            tool_name="quote",
            arguments='{"symbols":["NVDA"]}',
            content="NVDA last price: 190.25",
        )

        ledger = EvidenceLedger.from_outcomes([outcome], max_excerpt_chars=40)

        self.assertEqual(1, len(ledger.items))
        self.assertTrue(ledger.items[0].source.startswith("tool:quote:"))
        self.assertFalse(ledger.items[0].is_external)
        self.assertFalse(ledger.researched)
        self.assertIn("quote", ledger.render_source_list(include_tool_evidence=True))

    def test_tool_evidence_id_is_stable_across_json_key_order(self) -> None:
        first = _outcome(
            call_id="one",
            tool_name="quote",
            arguments='{"symbols":["NVDA"],"mode":"live"}',
            content="NVDA: 190.25",
        )
        second = _outcome(
            call_id="two",
            tool_name="quote",
            arguments='{"mode":"live", "symbols":["NVDA"]}',
            content="NVDA: 190.25",
        )

        first_id = EvidenceLedger.from_outcomes([first]).items[0].evidence_id
        second_id = EvidenceLedger.from_outcomes([second]).items[0].evidence_id

        self.assertEqual(first_id, second_id)

    def test_renders_concise_model_guidance_and_source_list(self) -> None:
        ledger = EvidenceLedger.from_outcomes([
            _outcome(
                call_id="one",
                tool_name="web",
                content="Primary filing says revenue was $10 billion.",
                provenance=("https://investor.example.com/filing",),
            )
        ])
        item = ledger.items[0]

        guidance = ledger.render_model_guidance()
        sources = ledger.render_source_list([item.evidence_id])

        self.assertIn(f"[{item.evidence_id}]", guidance)
        self.assertIn("never invent or alter", guidance)
        self.assertIn("Primary filing", guidance)
        self.assertIn(f"[{item.evidence_id}]", sources)
        self.assertIn("https://investor.example.com/filing", sources)

    def test_answer_audit_cases(self) -> None:
        # (name, ledger factory, answer template using {eid}, audit kwargs, expected audit fields)
        cases = (
            ("known_citation_accepted", _researched_ledger, "Revenue increased by 20%. [{eid}]", {},
             {"cited_ids": ("{eid}",), "lacks_citations": False, "unprovenanced_urls": (), "valid": True}),
            ("url_missing_from_provenance", _researched_ledger,
             "See [{eid}] and https://invented.example/report.", {},
             {"unprovenanced_urls": ("https://invented.example/report",), "valid": False}),
            ("researched_without_citation", _researched_ledger, "Revenue increased by 20 percent.", {},
             {"researched": True, "lacks_citations": True, "valid": False}),
            ("canonical_equivalent_url_accepted", _researched_ledger,
             "Source: https://EXAMPLE.com/results/#details", {},
             {"lacks_citations": False, "unprovenanced_urls": (), "valid": True}),
            ("unknown_evidence_id", _researched_ledger, "Unsupported claim [E-0000000000].", {},
             {"unknown_citation_ids": ("E-0000000000",), "lacks_citations": True}),
            ("malformed_evidence_id", _researched_ledger, "Unsupported claim [E-NOTREAL].", {},
             {"unknown_citation_ids": ("E-NOTREAL",)}),
            ("caller_requires_citations_without_urls", _quote_ledger, "NVDA is 190.25.",
             {"researched": True}, {"researched": True, "lacks_citations": True}),
        )
        for name, make_ledger, answer, kwargs, expected in cases:
            with self.subTest(name):
                ledger = make_ledger()
                evidence_id = ledger.items[0].evidence_id
                audit = ledger.audit_answer(answer.format(eid=evidence_id), **kwargs)
                for field, value in expected.items():
                    actual = getattr(audit, field)
                    if isinstance(value, bool):
                        self.assertEqual(value, bool(actual), field)
                        continue
                    if value == ("{eid}",):
                        value = (evidence_id,)
                    self.assertEqual(value, actual, field)

    def test_action_proposals_are_not_answer_evidence(self) -> None:
        outcomes = [
            _outcome(
                call_id="report",
                tool_name=REPORT_RESPONSE_ISSUE_TOOL_NAME,
                content="Archived inaccurate answer: https://example.com/incorrect",
                provenance=("https://example.com/incorrect",),
            ),
            _outcome(
                call_id="send",
                tool_name=SEND_CHANNEL_MESSAGE_TOOL_NAME,
                content="Proposed action: send a message after confirmation.",
            ),
            _outcome(
                call_id="reminder",
                tool_name=CREATE_REMINDER_TOOL_NAME,
                content="Proposed action: create a reminder after confirmation.",
            ),
        ]

        ledger = EvidenceLedger.from_outcomes(outcomes)

        self.assertEqual((), ledger.items)


def _researched_ledger() -> EvidenceLedger:
    return EvidenceLedger.from_outcomes([
        _outcome(
            call_id="one",
            tool_name="web",
            content="Official results reported 20 percent revenue growth.",
            provenance=("https://example.com/results",),
        )
    ])


def _quote_ledger() -> EvidenceLedger:
    return EvidenceLedger.from_outcomes([
        _outcome(call_id="one", tool_name="quote", content="NVDA: 190.25")
    ])


def _outcome(
    *,
    call_id: str,
    tool_name: str,
    content: str,
    arguments: str = "{}",
    status: ToolStatus = ToolStatus.OK,
    provenance: tuple[str, ...] = (),
) -> ToolOutcome:
    return tool_outcome(
        call_id=call_id,
        tool_name=tool_name,
        arguments=arguments,
        status=status,
        content=content,
        provenance=provenance,
    )
