"""Run-level evidence pipeline: grounding guidance, one bounded answer repair, and safe delivery."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from nycti.chat.action_confirmation import append_authoritative_action_cards
from nycti.chat.answer_delivery import normalize_discord_answer
from nycti.chat.evidence import CitationAudit, EvidenceLedger, strip_evidence_display
from nycti.chat.loop_messages import append_assistant_tool_call_message
from nycti.chat.orchestrator_support import increment_metric
from nycti.chat.run_state import AgentRun, AnswerProfile, CorrectionKind, EvidenceMode

if TYPE_CHECKING:
    from nycti.llm.client import LLMChatTurn

Metrics = dict[str, int | str] | None
_BROAD_QUOTE_COVERAGE_MIN = 8


def append_evidence_guidance(run: AgentRun, *, metrics: Metrics, request_text: str = "") -> None:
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
        "Tool-result decision: if the successful results cover the request, answer now. Call another tool only "
        "for a concrete unanswered requirement; do not broadly re-verify a successful specialized result."
    ]
    if "deep_research" in tool_names:
        lines.append(
            "When deep_research supplies the requested facts or comparison for every named subject, answer "
            "immediately from that result. Do not call web or url_extract merely to recheck, broaden, identify, "
            "or independently confirm the same facts; deep_research already performed search, extraction, and "
            "reduction. Call another tool only when a specific user-requested fact is absent or the result "
            "explicitly reports a failure or conflict."
        )
    if "annual_perf" in tool_names:
        lines.append(
            "annual_perf is sufficient for requested calendar-year returns and distributions unless a field is missing."
        )
    plan = run.answer_plan
    if (
        "web" in tool_names and "quote" not in run.successful_tools
        and plan is not None and "quote" in plan.eligible_tool_names
    ):
        lines.append(
            "For a remaining price or valuation requirement with a plausible ticker, call quote next. "
            "A search-result URL is not a user-supplied page request. Do not call url_extract merely "
            "to reconfirm a listing before trying the quote tool."
        )
    if "quote" in tool_names:
        quotes = ledger.quotes
        if quotes.valuations >= 2:
            lines.append(
                "For a requested valuation comparison, use the returned market caps/share counts with their stated "
                "timestamps and price basis, not intraday ranking headlines. Availability does not imply identical "
                "timestamps or an extended-hours valuation."
            )
        if quotes.largest_batch >= _BROAD_QUOTE_COVERAGE_MIN:
            lines.append(
                f"A quote batch returned data for {quotes.largest_batch} instruments. If those instruments cover the "
                "requested sector or universe, synthesize the snapshot now. Do not call calc merely to rank, compare, "
                "or format the returned moves, and request more quotes only for a concrete missing instrument "
                "required by the user."
            )
        lines.append(
            "Use each quote's timestamp and market-state/session fields to distinguish regular, premarket, "
            "after-hours, and unavailable data. Do not describe an instrument as live when its result lacks "
            "current-session evidence. For a current report, lead with the latest supported session, not an earlier "
            "close copied from chat. Preserve an explicit historical/closing request. Separate extended-hours "
            "change vs regular close from regular-session change vs previous close; neither is a rolling 24h return. "
            "If newer-session data is missing, say so instead of claiming the close is current."
        )
        if quotes.largest_batch and quotes.timestamped < quotes.largest_batch:
            lines.append(
                f"Only {quotes.timestamped} of {quotes.largest_batch} successful quote results include an explicit "
                "timestamp; label the remaining coverage as unavailable or unverified rather than current."
            )
        if "web" in tool_names:
            lines.append(
                "For a current single-company move, a successful company-news search that surfaces no specific "
                "event is itself useful evidence when paired with the quote and same-session market context. State "
                "that no company-specific catalyst surfaced and give the supported broader context; do not call web "
                "again just to manufacture a more specific cause. Search again only if the first result failed, used "
                "the wrong company/date, or conflicts with another result."
            )
    return lines


def request_answer_repair(
    run: AgentRun,
    turn: LLMChatTurn,
    *,
    metrics: Metrics,
    request_text: str = "",
    required_quote_symbols: tuple[str, ...] = (),
    available_tool_names: set[str] | None = None,
    quote_verification_prompt: str = "",
) -> bool:
    """Collect all draft defects before spending the single answer-repair turn."""
    defects: list[tuple[str, str]] = []  # (requirement, metric counter)
    if quote_verification_prompt:
        defects.append((quote_verification_prompt, "quote_verification_correction_count"))

    rendered_report = any(outcome.tool_name == "market_report" and outcome.direct_reply for outcome in run.outcomes)
    required = () if rendered_report else tuple(dict.fromkeys(symbol.upper() for symbol in required_quote_symbols))
    ledger = run.evidence
    missing_quotes = tuple(symbol for symbol in required if symbol not in ledger.quotes.attempted)
    if missing_quotes and "quote" in (available_tool_names or set()):
        defects.append((
            "Quote only the missing required symbols: " + ", ".join(missing_quotes)
            + ". Use disjoint parallel calls if needed, then cover the whole requested set.",
            "watchlist_quote_correction_count",
        ))
        if metrics is not None:
            metrics["watchlist_quote_missing_symbols"] = ", ".join(missing_quotes)

    coverage = required or tuple(s for s in ledger.quotes.complete if _mentions_symbol(request_text, s))
    missing_answer = tuple(symbol for symbol in coverage if not _mentions_symbol(turn.text, symbol))
    if len(coverage) >= 2 and missing_answer and not missing_quotes:
        defects.append((
            "Use the existing quote evidence to include: " + ", ".join(missing_answer)
            + ". Include price and percent move when available; identify failed quotes as unavailable.",
            "quote_coverage_correction_count",
        ))
        if metrics is not None:
            metrics["quote_coverage_missing_symbols"] = ", ".join(missing_answer)

    if run.evidence_mode == EvidenceMode.CITED:
        audit = _audit(run, turn.text, metrics)
        if ledger.items and not audit.valid:
            defects.append((
                "Revise the answer once to satisfy the evidence contract (" + audit.repair_problems()
                + "). Cite supporting IDs exactly as `[E-…]`, use no URL outside the ledger, "
                "and state uncertainty where the evidence is insufficient. Do not call more tools.\n\n"
                + ledger.render_model_guidance(),
                "evidence_repair_count",
            ))

    if not defects or not run.use_correction(CorrectionKind.ANSWER_REPAIR):
        return False
    append_assistant_tool_call_message(run.messages, turn)
    run.messages.append({
        "role": "user",
        "content": (
            "Revise this draft once to address the following requirements together. "
            "Use existing results; call tools only for missing evidence.\n"
            + "\n".join(f"- {requirement}" for requirement, _ in defects)
        ),
    })
    increment_metric(metrics, "answer_repair_count")
    for _, counter in defects:
        increment_metric(metrics, counter)
    return True


def prepare_answer_for_delivery(run: AgentRun, answer: str, *, metrics: Metrics) -> str:
    normalized = normalize_discord_answer(answer, request_text=run.request_text)
    if normalized != answer:
        increment_metric(metrics, "structured_answer_normalized_count")
    cited = run.evidence_mode == EvidenceMode.CITED
    safe = normalized if cited else strip_evidence_display(normalized)
    ledger = run.evidence
    if ledger.items:
        _record_ledger_metrics(ledger, metrics)
        audit = _audit(run, normalized, metrics)
        safe = audit.sanitize(safe)
        if safe != normalized:
            increment_metric(metrics, "evidence_sanitized_answer_count")
        if cited and (sources := ledger.delivery_source_list(audit, safe)):
            safe = f"{safe.rstrip()}\n\n{sources}"
    safe = append_authoritative_action_cards(safe, run.outcomes)
    # Mixed research/report turns still deliver the exact server-rendered rows.
    blocks = [outcome.direct_reply for outcome in run.outcomes if outcome.direct_reply]
    return "\n\n".join([*dict.fromkeys(blocks), safe]).strip() if blocks else safe


def _mentions_symbol(text: str, symbol: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9]){re.escape(symbol)}(?![A-Za-z0-9])"
    return re.search(pattern, text, re.IGNORECASE) is not None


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
