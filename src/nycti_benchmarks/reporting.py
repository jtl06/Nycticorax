"""Common benchmark projections for stored attempts, Discord and the CLI."""
from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from nycti_benchmarks.contracts import LiveBenchmarkAttempt, LiveBenchmarkStatus, LiveBenchmarkSuiteResult
from nycti_benchmarks.storage import LiveBenchmarkAttemptInput
from nycti_benchmarks.suite import aggregate_live_benchmark_suite


def build_live_benchmark_attempt_input(
    attempt: LiveBenchmarkAttempt,
    *,
    manifest_version: int,
) -> LiveBenchmarkAttemptInput:
    execution = attempt.execution
    metrics = dict(execution.metrics) if execution is not None else {}
    failed_checks = attempt.evaluation.failed_checks
    if attempt.evaluation.reason:
        failed_checks = (*failed_checks, attempt.evaluation.reason)
    artifact: Mapping[str, object] | None = None
    if attempt.status in {LiveBenchmarkStatus.FAIL, LiveBenchmarkStatus.ERROR}:
        artifact_metrics = {
            key: value
            for key, value in metrics.items()
            if not key.startswith("_diagnostic_") and key != "agent_trace"
        }
        artifact = {
            "prompt": attempt.case.prompt,
            "description": attempt.case.description,
            "answer": execution.answer if execution is not None else "",
            "started_at": attempt.started_at,
            "evaluation_reason": attempt.evaluation.reason,
            "checks": [
                {
                    "id": check.check_id,
                    "passed": check.passed,
                    "detail": check.detail,
                }
                for check in attempt.evaluation.checks
            ],
            "metrics": artifact_metrics,
            "agent_trace": metrics.get("agent_trace", ""),
        }
        # Raw diagnostics are stored under stable artifact names without the private metric prefix.
        for key in ("diagnostic_agent_messages_json", "diagnostic_agent_steps_json", "tool_schemas_json"):
            artifact[key] = metrics.get("_diagnostic_" + key.removeprefix("diagnostic_"), "[]")
        if not attempt.case.context.is_empty:
            artifact["fixture_context"] = {
                "personal_profile": attempt.case.context.personal_profile,
                "memories": attempt.case.context.memories,
                "memory_snapshot": attempt.case.context.memory_snapshot,
            }
        if not attempt.case.discord.is_empty:
            artifact["synthetic_discord"] = {
                key: [
                    {"author": m.author, "content": m.content, "minutes_ago": m.minutes_ago}
                    for m in getattr(attempt.case.discord, key)
                ]
                for key in ("recent_messages", "reply_chain")
            }
    called_tools = execution.resolved_called_tools if execution is not None else ()
    return LiveBenchmarkAttemptInput(
        batch_id=attempt.batch_id,
        suite_version=str(manifest_version),
        case_id=attempt.case.case_id,
        attempt_index=attempt.attempt_index,
        mode=attempt.case.mode.value,
        status=attempt.status.value,
        score=attempt.evaluation.score,
        max_score=attempt.evaluation.max_score,
        failed_checks=failed_checks,
        agent_run_id=_optional_metric(metrics, "agent_run_id"),
        model=_optional_metric(metrics, "active_chat_model", "chat_model"),
        provider=_optional_metric(metrics, "active_chat_provider"),
        profile=_optional_metric(metrics, "answer_profile"),
        prompt_tokens=_int_metric(metrics, "chat_prompt_tokens"),
        completion_tokens=_int_metric(metrics, "chat_completion_tokens"),
        total_tokens=_int_metric(metrics, "agent_total_tokens", "chat_total_tokens"),
        latency_ms=attempt.latency_ms,
        tools_called=called_tools,
        error=(
            attempt.evaluation.reason
            if attempt.status == LiveBenchmarkStatus.ERROR
            else None
        ),
        failure_artifact=artifact,
        created_at=attempt.started_at,
    )


def format_live_benchmark_suite_summary(
    result: LiveBenchmarkSuiteResult,
    *,
    stored_ids: Mapping[str, int] | None = None,
) -> str:
    ids = stored_ids or {}
    aggregate = aggregate_live_benchmark_suite(result)
    lines = [
        f"**Live LLM benchmark `{result.batch_id[:12]}`**",
        (
            f"mode `{result.mode.value}` · {len(result.attempts)} attempt(s) · "
            f"{result.count('pass')} pass · {result.count('fail')} fail · "
            f"{result.count('error')} error · {result.count('skip')} skip · "
            f"{result.latency_ms / 1000:.1f}s"
        ),
        (
            f"quality `{aggregate.check_score}/{aggregate.check_max_score}` "
            f"({aggregate.check_rate:.0%}) · e2e avg `{aggregate.latency_avg_ms}ms` · "
            f"p50 `{aggregate.latency_p50_ms}ms` · p90 `{aggregate.latency_p90_ms}ms`"
        ),
    ]
    for attempt in result.attempts:
        score = f"{attempt.evaluation.score}/{attempt.evaluation.max_score}"
        row_id = ids.get(attempt.attempt_id)
        stored = f" · log `#{row_id}`" if row_id is not None else ""
        lines.append(
            f"- `{attempt.case.case_id}` #{attempt.attempt_index}: "
            f"**{attempt.status.value.upper()}** {score}{stored}"
        )
    if result.observer_errors:
        lines.append(
            f"Storage warning: {len(result.observer_errors)} attempt record(s) could not be saved."
        )
    if result.count(LiveBenchmarkStatus.FAIL) or result.count(LiveBenchmarkStatus.ERROR):
        lines.append("Use `/benchmark failures` and `/benchmark trace` to inspect saved failures.")
    return bounded_notice("\n".join(lines))


def format_live_benchmark_failures(failures: Collection[Any]) -> str:
    if not failures:
        return "No unexpired live-benchmark failures are stored."
    lines = ["**Recent live-benchmark failures**"]
    for failure in failures:
        model = failure.model or "unknown model"
        lines.append(
            f"- `#{failure.id}` **{failure.status.upper()}** `{failure.case_id}` "
            f"#{failure.attempt_index} · {failure.score:g}/{failure.max_score:g} · "
            f"{failure.latency_ms / 1000:.1f}s · `{model}`"
        )
    lines.append("Download one with `/benchmark trace failure_id:<id>`.")
    return bounded_notice("\n".join(lines))


def format_live_benchmark_batch_report(
    result: LiveBenchmarkSuiteResult,
    *,
    stored_ids: Mapping[str, int] | None = None,
) -> str:
    ids = stored_ids or {}
    aggregate = aggregate_live_benchmark_suite(result)
    lines = [
        "# Nycti Live LLM Benchmark",
        "",
        f"- Batch: `{result.batch_id}`",
        f"- Manifest version: `{result.manifest_version}`",
        f"- Mode: `{result.mode.value}`",
        f"- Evidence: `{result.evidence_mode}`",
        f"- Started: `{result.started_at.isoformat()}`",
        f"- Runtime: `{result.latency_ms / 1000:.1f}s`",
        f"- Pass rate: `{aggregate.pass_count}/{aggregate.attempt_count}` ({aggregate.pass_rate:.1%})",
        (
            f"- Check score: `{aggregate.check_score}/{aggregate.check_max_score}` "
            f"({aggregate.check_rate:.1%})"
        ),
        (
            f"- End-to-end latency: avg `{aggregate.latency_avg_ms}ms`, "
            f"p50 `{aggregate.latency_p50_ms}ms`, p90 `{aggregate.latency_p90_ms}ms`, "
            f"max `{aggregate.latency_max_ms}ms`"
        ),
        (
            f"- Agent averages: reply `{aggregate.reply_generation_avg_ms}ms`, "
            f"turns `{aggregate.model_turns_avg:g}`, tools `{aggregate.tool_calls_avg:g}`, "
            f"tokens `{aggregate.tokens_avg}`"
        ),
        "",
        (
            "| Case | Attempt | Status | Score | Model | Provider | Tools called | "
            "Turns | Tokens | Stop reason | Log ID | Runtime |"
        ),
        "| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |",
    ]
    for attempt in result.attempts:
        row_id = ids.get(attempt.attempt_id)
        execution = attempt.execution
        metrics = execution.metrics if execution is not None else {}
        tools = (
            ", ".join(execution.resolved_called_tools)
            if execution is not None
            else ""
        )
        lines.append(
            f"| `{attempt.case.case_id}` | {attempt.attempt_index} | "
            f"{attempt.status.value.upper()} | {attempt.evaluation.score}/{attempt.evaluation.max_score} | "
            f"{_report_metric(metrics, 'active_chat_model', 'chat_model')} | "
            f"{_report_metric(metrics, 'active_chat_provider')} | "
            f"{_markdown_table_cell(tools)} | "
            f"{_report_int_metric(metrics, 'agent_model_turn_count')} | "
            f"{_report_int_metric(metrics, 'agent_total_tokens', 'chat_total_tokens')} | "
            f"{_report_metric(metrics, 'agent_stop_reason')} | "
            f"{row_id if row_id is not None else '-'} | {attempt.latency_ms / 1000:.1f}s |"
        )
    noteworthy = [
        attempt
        for attempt in result.attempts
        if attempt.status in {LiveBenchmarkStatus.FAIL, LiveBenchmarkStatus.ERROR}
    ]
    if noteworthy:
        lines.extend(("", "## Failures and errors", ""))
        for attempt in noteworthy:
            lines.append(
                f"- `{attempt.case.case_id}` attempt {attempt.attempt_index}: "
                + "; ".join(
                    (*attempt.evaluation.failed_checks, attempt.evaluation.reason)
                ).strip("; ")
            )
    if result.observer_errors:
        lines.extend(("", "## Storage warnings", ""))
        lines.extend(f"- {error}" for error in result.observer_errors)
    return "\n".join(lines).strip() + "\n"


def _optional_metric(
    metrics: Mapping[str, int | str],
    *names: str,
) -> str | None:
    for name in names:
        value = str(metrics.get(name, "") or "").strip()
        if value and value.casefold() not in {"none", "(none)", "unknown"}:
            return value
    return None


def _first_int_metric(metrics: Mapping[str, int | str], names: tuple[str, ...]) -> int | None:
    for name in (n for n in names if n in metrics):
        try:
            return max(int(metrics[name]), 0)
        except (TypeError, ValueError):
            continue
    return None


def _int_metric(metrics: Mapping[str, int | str], *names: str) -> int:
    return _first_int_metric(metrics, names) or 0


def _report_metric(metrics: Mapping[str, int | str], *names: str) -> str:
    value = next((str(metrics[n]).strip() for n in names if n in metrics and str(metrics[n]).strip()), "")
    return _markdown_table_cell(value) if value else "-"


def _report_int_metric(metrics: Mapping[str, int | str], *names: str) -> str:
    value = _first_int_metric(metrics, names)
    return "-" if value is None else f"{value:,}"


def _markdown_table_cell(value: object) -> str:
    rendered = " ".join(str(value).split()).replace("|", "\\|")
    return rendered or "-"


def bounded_notice(text: str, limit: int = 1950) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n… output truncated"
    return text[: max(limit - len(suffix), 0)].rstrip() + suffix
