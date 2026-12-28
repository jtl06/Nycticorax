"""Run-level evidence pipeline: grounding guidance, one bounded answer repair, and safe delivery."""
from __future__ import annotations

from typing import TYPE_CHECKING

from nycti.chat.action_confirmation import append_authoritative_action_cards
from nycti.chat.evidence import CitationAudit, EvidenceLedger, strip_evidence_display
from nycti.chat.loop_messages import append_assistant_tool_call_message
from nycti.chat.orchestrator_support import increment_metric
from nycti.chat.contracts import AnswerProfile, EvidenceMode
from nycti.chat.run_state import AgentRun, CorrectionKind

if TYPE_CHECKING:
    from nycti.llm.types import LLMChatTurn

Metrics = dict[str, int | str] | None
_BROAD_QUOTE_COVERAGE_MIN = 8


def append_evidence_guidance(run: AgentRun, *, metrics: Metrics) -> None:
    """Replace the single refreshable guidance message with the current bounded ledger view."""
    ledger = run.evidence
    _record_ledger_metrics(ledger, metrics)
    text, tool_names = ledger.guidance_with_tools(include_citations=run.evidence_mode == EvidenceMode.CITED)
    if not tool_names:
        return
    content = text + "\n\n" + " ".join(_decision_lines(run, ledger, tool_names))
    previous = run.evidence_guidance_message
    if previous is not None:
        run.messages[:] = [message for message in run.messages if message is not previous]
    message: dict[str, object] = {"role": "user", "content": content}
    run.messages.append(message)
    run.evidence_guidance_message = message
    if metrics is not None:
        metrics["evidence_guidance_chars"] = len(content)
        if previous is not None and previous.get("content") != content:
            increment_metric(metrics, "evidence_guidance_refresh_count")


def _decision_lines(run: AgentRun, ledger: EvidenceLedger, tool_names: set[str]) -> list[str]:
    lines = [
        "Tool-result decision: if the successful results cover the request, answer now. "
        "Call another tool only for a concrete gap, failure or conflict."
    ]
    if "deep_research" in tool_names:
        lines.append("Use deep_research directly; do not repeat web or url_extract just to recheck it.")
    if "annual_perf" in tool_names:
        lines.append("annual_perf is sufficient for calendar-year returns and distributions.")
    plan = run.answer_plan
    if "quote" not in tool_names:
        if ("web" in tool_names and plan and "quote" in plan.eligible_tool_names
                and "quote" not in run.successful_tools):
            lines.append("For a missing price or valuation with a plausible ticker, call quote next. "
                         "A search-result URL alone is not a reason to call url_extract.")
        return lines

    quotes = ledger.quotes
    lines.append(
        "Respect historical requests; otherwise use the latest supported session, never a stale close as live. "
        "Distinguish extended vs close from regular vs previous close; neither is a rolling 24h return."
    )
    if quotes.valuations >= 2:
        lines.append("Compare market caps/share counts on their stated price basis and timestamps, not ranking headlines.")
    if quotes.largest_batch >= _BROAD_QUOTE_COVERAGE_MIN:
        lines.append(f"Batch: data for {quotes.largest_batch} instruments. Summarize if sufficient; no calc just to rank.")
    if quotes.timestamped < quotes.largest_batch:
        lines.append(f"Only {quotes.timestamped} of {quotes.largest_batch} are timestamped; label the rest unverified.")
    if "web" in tool_names:
        lines.append("If a relevant news search found no specific catalyst, say so and explain supported market "
                     "context. Do not repeat the search unless failed, conflicting or wrong company/date.")
    return lines


def request_answer_repair(run: AgentRun, turn: LLMChatTurn, *, metrics: Metrics) -> bool:
    """Only a failed citation contract can ask for a revised draft."""
    if run.evidence_mode != EvidenceMode.CITED or not run.evidence.items:
        return False
    audit = _audit(run, turn.text, metrics)
    if audit.valid or not run.use_correction(CorrectionKind.ANSWER_REPAIR):
        return False
    append_assistant_tool_call_message(run.messages, turn)
    run.messages.append({
        "role": "user",
        "content": (
            "Revise the answer once to satisfy the evidence contract (" + audit.repair_problems()
            + "). Cite supporting IDs exactly as `[E-…]`, use no URL outside the ledger, "
            "and state uncertainty where the evidence is insufficient. "
            "Use existing results. Do not call more tools."
            + ("" if run.evidence_guidance_message else "\n\n" + run.evidence.render_model_guidance())
        ),
    })
    increment_metric(metrics, "answer_repair_count")
    increment_metric(metrics, "evidence_repair_count")
    return True


def prepare_answer_for_delivery(run: AgentRun, answer: str, *, metrics: Metrics) -> str:
    cited = run.evidence_mode == EvidenceMode.CITED
    safe = answer if cited else strip_evidence_display(answer)
    ledger = run.evidence
    if ledger.items:
        _record_ledger_metrics(ledger, metrics)
        audit = _audit(run, answer, metrics)
        safe = audit.sanitize(safe)
        if safe != answer:
            increment_metric(metrics, "evidence_sanitized_answer_count")
        if cited and (sources := ledger.delivery_source_list(audit, safe)):
            safe = f"{safe.rstrip()}\n\n{sources}"
    return append_authoritative_action_cards(
        safe, (o.result.proposal for o in run.outcomes if o.result.proposal is not None),
    )


def _audit(run: AgentRun, answer: str, metrics: Metrics) -> CitationAudit:
    """Audit against the run's citation contract and record any failure."""
    ledger = run.evidence
    deep = run.answer_plan is not None and run.answer_plan.profile == AnswerProfile.DEEP
    require = run.evidence_mode == EvidenceMode.CITED and (ledger.researched or bool(ledger.items and deep))
    audit = ledger.audit_answer(answer, researched=require)
    if metrics is None or audit.valid:
        return audit
    increment_metric(metrics, "evidence_audit_failure_count")
    metrics["evidence_unknown_citation_count"] = len(audit.unknown_citation_ids)
    metrics["evidence_unprovenanced_url_count"] = len(audit.unprovenanced_urls)
    metrics["evidence_missing_citation_count"] = int(audit.lacks_citations)
    return audit


def _record_ledger_metrics(ledger: EvidenceLedger, metrics: Metrics) -> None:
    if metrics is None:
        return
    metrics["evidence_item_count"] = len(ledger.items)
    metrics["evidence_external_source_count"] = len(ledger.provenance_urls)
    if sources := ledger.public_sources:
        metrics["_reply_sources"] = "\n".join(sources)
