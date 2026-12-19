from __future__ import annotations

import asyncio
import base64
from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import UTC, datetime
import json
import logging
import math
from pathlib import Path
import re
import statistics
import time
from urllib.parse import urlsplit
from uuid import uuid4

from nycti.agent_trace import diagnostic_steps
from nycti_benchmarks import benchmark_file
from nycti_benchmarks.manifest import parse_live_benchmark_manifest
from nycti_benchmarks.contracts import (
    AvailableToolResolver,
    LIVE_BENCHMARK_IMAGE_MIME_TYPES,
    LiveBenchmarkAggregate,
    LiveBenchmarkAttempt,
    LiveBenchmarkCase,
    LiveBenchmarkCheckResult,
    LiveBenchmarkEvaluation,
    LiveBenchmarkExecution,
    LiveBenchmarkExecutor,
    LiveBenchmarkManifest,
    LiveBenchmarkMode,
    LiveBenchmarkObserver,
    LiveBenchmarkStatus,
    LiveBenchmarkSuiteResult,
    MAX_LIVE_BENCHMARK_IMAGE_BYTES,
    MAX_LIVE_BENCHMARK_REPEATS,
)
from nycti.chat.tools.schemas import IMAGE_SEARCH_TOOL_NAME
from nycti_benchmarks.scenarios import case_with_scenario_history as _case_with_scenario_history
from nycti_benchmarks.diagnostics import (
    grounding_passed,
    infrastructure_error,
    numeric_metric,
    observed_tool_call_count,
    report_values,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_LIVE_BENCHMARK_MANIFEST_PATH = benchmark_file("live_cases.json")

_MARKDOWN_IMAGE_RE = re.compile(
    r"!\[[^\]\r\n]*\]\(\s*<?(?P<url>https?://[^)\s>]+)>?"
    r"(?:\s+[\"'][^\"']*[\"'])?\s*\)",
    re.IGNORECASE,
)
_MARKDOWN_LINK_RE = re.compile(
    r"(?<!!)\[[^\]\r\n]*\]\(\s*<?https?://[^)\s>]+>?"
    r"(?:\s+[\"'][^\"']*[\"'])?\s*\)",
    re.IGNORECASE,
)
_RAW_URL_RE = re.compile(r"https?://[^\s<>()\]]+", re.IGNORECASE)
_EVIDENCE_MARKERS_ONLY_RE = re.compile(
    r"(?:\[E-[A-Z0-9]{1,64}\]\s*)*",
    re.IGNORECASE,
)
_IMAGE_PATH_SUFFIXES = (".avif", ".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp")


def load_live_benchmark_manifest(
    path: str | Path | None = None,
) -> LiveBenchmarkManifest:
    manifest_path = Path(path) if path is not None else DEFAULT_LIVE_BENCHMARK_MANIFEST_PATH
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Live benchmark manifest not found at {manifest_path}. "
            "Deploy the repository's benchmarks/live_cases.json file with the application."
        ) from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Live benchmark manifest {manifest_path} is not valid JSON: {exc}"
        ) from exc
    return replace(
        parse_live_benchmark_manifest(raw),
        asset_root=manifest_path.resolve().parent,
    )


def load_live_benchmark_image_data_uri(
    manifest: LiveBenchmarkManifest,
    case: LiveBenchmarkCase,
) -> str | None:
    """Load one packaged benchmark image without depending on an external URL."""
    if not case.image_fixture:
        return None
    if manifest.asset_root is None:
        raise ValueError(
            f"Live benchmark case {case.case_id} has an image fixture but no asset root"
        )
    asset_root = manifest.asset_root.resolve()
    image_path = (asset_root / case.image_fixture).resolve()
    if not image_path.is_relative_to(asset_root):
        raise ValueError(
            f"Live benchmark case {case.case_id} image fixture escapes the asset root"
        )
    try:
        image_bytes = image_path.read_bytes()
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Live benchmark image fixture not found at {image_path}"
        ) from exc
    if len(image_bytes) > MAX_LIVE_BENCHMARK_IMAGE_BYTES:
        raise ValueError(
            f"Live benchmark image fixture {image_path} exceeds "
            f"{MAX_LIVE_BENCHMARK_IMAGE_BYTES} bytes"
        )
    mime_type = LIVE_BENCHMARK_IMAGE_MIME_TYPES[image_path.suffix.casefold()]
    payload = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime_type};base64,{payload}"


def _ranked_caps(answer: str, symbols: Collection[str]) -> list[tuple[str, float]]:
    """One cap per requested ticker, in reply order. Reject a second list or extra rows."""
    names = "|".join(map(re.escape, symbols))
    text = answer.replace("*", "").replace("`", "")
    if re.search(r"(?:\bUSD|\$|\bin)\s*(?:b|bn|billions?)\b", text, re.IGNORECASE):
        # A compact code block may put units in the heading instead of every row.
        text = re.sub(r"(?m)^([ \t|#\d.)-]*[A-Z]{2,5}[ \t|$\d.]*\d)[ \t|]*$", r"\1B", text)
    amount = re.compile(r"(?<![\d.,-])(\d+(?:\.\d+)?)\s*(b|bn|billion|t|tn|trillion)\b", re.IGNORECASE)
    parts = re.split(rf"\b({names})\b", text, flags=re.IGNORECASE)
    if amount.search(parts[0]):
        return []
    rows: list[tuple[str, float]] = []
    for symbol, body in zip(parts[1::2], parts[2::2], strict=True):
        matches = amount.findall(body)
        if len(matches) != 1:
            return []
        value, unit = matches[0]
        rows.append((symbol.upper(), float(value) * (1000 if unit.lower().startswith("t") else 1)))
    return rows


def evaluate_live_benchmark(
    case: LiveBenchmarkCase,
    execution: LiveBenchmarkExecution,
) -> LiveBenchmarkEvaluation:
    infrastructure_failure = infrastructure_error(
        error=execution.error,
        metrics=execution.metrics,
    )
    if infrastructure_failure:
        return LiveBenchmarkEvaluation(
            status=LiveBenchmarkStatus.ERROR,
            reason=infrastructure_failure,
        )

    answer = execution.answer.strip()
    metrics = execution.metrics
    called_tools = execution.resolved_called_tools
    called_set = frozenset(called_tools)
    successful_set = frozenset(execution.resolved_successful_tools)
    expected = case.checks
    checks: list[LiveBenchmarkCheckResult] = []

    def add(check_id: str, passed: bool, detail: str) -> None:
        checks.append(LiveBenchmarkCheckResult(check_id=check_id, passed=passed, detail=detail))

    add("answer:not_empty", bool(answer), "answer was non-empty" if answer else "answer was empty")
    if expected.required_document:
        # A search hit, an empty extraction or a guessed number is not a document read.
        opened = any(
            call.get("tool") == "url_extract" and call.get("status") == "ok"
            and isinstance(args := call.get("arguments"), dict)
            and args.get("url") == expected.required_document
            and str(call.get("content") or "").strip()
            for call in diagnostic_steps(metrics.get("_diagnostic_tool_fixtures_json"))
        )
        add("evidence:document", opened, f"read {expected.required_document}: {opened}")
    if expected.ranked_caps_usd_b:
        ranking = sorted(expected.ranked_caps_usd_b.items(), key=lambda row: row[1], reverse=True)
        caps = _ranked_caps(answer, expected.ranked_caps_usd_b)
        add("answer:ranked_caps", caps == ranking, f"USD billions: delivered {caps}; expected {ranking}")
    for index, pattern in enumerate(expected.answer_regex, start=1):
        found = re.search(pattern, answer, re.IGNORECASE | re.DOTALL) is not None
        add(
            f"answer:matches:{index}",
            found,
            f"required pattern {pattern!r} was {'found' if found else 'missing'}",
        )
    for index, group in enumerate(expected.answer_regex_groups, start=1):
        flags = re.DOTALL if group.case_sensitive else re.IGNORECASE | re.DOTALL
        matched = sum(re.search(pattern, answer, flags) is not None for pattern in group.patterns)
        add(
            f"answer:matches_group:{index}",
            matched >= group.minimum,
            f"matched {matched} of {len(group.patterns)} distinct patterns; "
            f"required at least {group.minimum}",
        )
    for index, pattern in enumerate(expected.forbidden_answer_regex, start=1):
        found = re.search(pattern, answer, re.IGNORECASE | re.DOTALL) is not None
        add(
            f"answer:forbidden:{index}",
            not found,
            f"forbidden pattern {pattern!r} was {'found' if found else 'absent'}",
        )
    if expected.image_delivery_required:
        delivered = _has_deliverable_image(answer, metrics=metrics)
        add(
            "answer:image_delivery",
            delivered,
            f"answer contained {'a' if delivered else 'no'} Markdown image or bare image URL",
        )

    for tool_name in expected.required_tools:
        ok = tool_name in successful_set
        add(f"tool:succeeded:{tool_name}", ok, f"{tool_name} {'succeeded' if ok else 'did not succeed'}")
    for tool_name in expected.required_attempted_tools:
        ok = tool_name in called_set
        add(f"tool:attempted:{tool_name}", ok, f"{tool_name} was {'attempted' if ok else 'not attempted'}")
    if expected.required_any_tools:
        observed = [name for name in expected.required_any_tools if name in successful_set]
        add(
            "tool:called_any",
            bool(observed),
            (
                "succeeded with " + ", ".join(observed)
                if observed
                else "none succeeded: " + ", ".join(expected.required_any_tools)
            ),
        )
    for tool_name in expected.forbidden_tools:
        was_called = tool_name in called_set
        add(
            f"tool:not_called:{tool_name}",
            not was_called,
            f"{tool_name} was {'called' if was_called else 'not called'}",
        )

    for kind, bounds in (("min", expected.metric_min), ("max", expected.metric_max)):
        for metric_name, bound in bounds.items():
            observed_numeric = numeric_metric(metrics.get(metric_name))
            within = observed_numeric is not None and (
                observed_numeric >= bound if kind == "min" else observed_numeric <= bound
            )
            add(
                f"metric:{kind}:{metric_name}",
                within,
                f"observed {metrics.get(metric_name)!r}; "
                f"required at {'least' if kind == 'min' else 'most'} {bound:g}",
            )
    for metric_name, expected_value in expected.metric_equals.items():
        observed_metric = metrics.get(metric_name)
        add(
            f"metric:equals:{metric_name}",
            observed_metric == expected_value
            or (isinstance(observed_metric, str) and observed_metric == str(expected_value)),
            f"observed {observed_metric!r}; required {expected_value!r}",
        )

    for name, view, target in (("prices", "quotes", expected.report_prices),
                               ("returns", "performance", expected.report_returns)):
        if target:
            delivered_rows = report_values(metrics, view=view)
            add(f"report:{name}", delivered_rows == target, f"delivered {delivered_rows}; expected {target}")
    if expected.grounding_required:
        grounded = grounding_passed(metrics)
        add(
            "grounding:valid",
            grounded,
            "grounded-answer metrics passed" if grounded else "no successful grounded-answer metric was recorded",
        )
    if expected.max_answer_chars is not None:
        limit = expected.max_answer_chars
        add("answer:max_chars", len(answer) <= limit, f"answer length was {len(answer)}; limit is {limit}")
    if expected.max_tool_calls is not None:
        observed_calls = observed_tool_call_count(metrics, called_tools)
        limit = expected.max_tool_calls
        add("tool:max_calls", observed_calls <= limit, f"tool call count was {observed_calls}; limit is {limit}")

    passed = all(check.passed for check in checks)
    status = LiveBenchmarkStatus.PASS if passed else LiveBenchmarkStatus.FAIL
    return LiveBenchmarkEvaluation(status=status, checks=tuple(checks))


def aggregate_live_benchmark_suite(
    result: LiveBenchmarkSuiteResult,
) -> LiveBenchmarkAggregate:
    active_attempts = tuple(
        attempt
        for attempt in result.attempts
        if attempt.status != LiveBenchmarkStatus.SKIP
    )
    evaluated_attempts = tuple(
        attempt for attempt in active_attempts if attempt.evaluation.max_score > 0
    )
    latencies = [attempt.latency_ms for attempt in active_attempts]
    reply_latencies = _attempt_numeric_metrics(
        active_attempts,
        "reply_generation_ms",
    )
    turns = _attempt_numeric_metrics(active_attempts, "agent_model_turn_count")
    tool_calls = _attempt_numeric_metrics(active_attempts, "agent_tool_call_count")
    tokens = _attempt_numeric_metrics(
        active_attempts,
        "agent_total_tokens",
        "chat_total_tokens",
    )
    check_score = sum(attempt.evaluation.score for attempt in evaluated_attempts)
    check_max_score = sum(
        attempt.evaluation.max_score for attempt in evaluated_attempts
    )
    pass_count = sum(
        attempt.status == LiveBenchmarkStatus.PASS for attempt in active_attempts
    )
    return LiveBenchmarkAggregate(
        attempt_count=len(active_attempts),
        skipped_count=result.count(LiveBenchmarkStatus.SKIP),
        pass_count=pass_count,
        fail_count=result.count(LiveBenchmarkStatus.FAIL),
        error_count=result.count(LiveBenchmarkStatus.ERROR),
        pass_rate=_ratio(pass_count, len(active_attempts)),
        check_score=check_score,
        check_max_score=check_max_score,
        check_rate=_ratio(check_score, check_max_score),
        latency_avg_ms=_average_int(latencies),
        latency_p50_ms=_percentile(latencies, 0.50),
        latency_p90_ms=_percentile(latencies, 0.90),
        latency_max_ms=max(latencies, default=0),
        reply_generation_avg_ms=_average_int(reply_latencies),
        model_turns_avg=_average_float(turns),
        tool_calls_avg=_average_float(tool_calls),
        tokens_avg=_average_int(tokens),
    )


async def run_live_benchmark_suite(
    *,
    execute_case: LiveBenchmarkExecutor,
    manifest: LiveBenchmarkManifest | None = None,
    mode: LiveBenchmarkMode | str = LiveBenchmarkMode.FIXTURES,
    case_id: str | Collection[str] | None = None,
    repeats: int = 1,
    on_attempt: LiveBenchmarkObserver | None = None,
    available_tools: AvailableToolResolver | None = None,
    batch_id: str | None = None,
) -> LiveBenchmarkSuiteResult:
    """Run selected real-LLM cases sequentially and report every attempt.

    The callback is intentionally injected: production uses Nycti's real
    foreground model while unit tests remain deterministic and offline.
    """

    selected_mode = LiveBenchmarkMode(mode)
    if (
        not isinstance(repeats, int)
        or isinstance(repeats, bool)
        or not 1 <= repeats <= MAX_LIVE_BENCHMARK_REPEATS
    ):
        raise ValueError(
            f"repeats must be between 1 and {MAX_LIVE_BENCHMARK_REPEATS}"
        )
    active_manifest = manifest or load_live_benchmark_manifest()
    selected_cases = [
        case
        for case in active_manifest.cases
        if selected_mode == LiveBenchmarkMode.ALL or case.mode == selected_mode
    ]
    if case_id is not None:
        requested = {case_id} if isinstance(case_id, str) else set(case_id)
        missing = requested.difference(case.case_id for case in selected_cases)
        if missing:
            raise ValueError(f"Unknown {selected_mode} benchmark case(s): " + ", ".join(sorted(missing)))
        # Replay the prefix of each scenario once, in manifest order, even with overlapping selections.
        through: dict[tuple[LiveBenchmarkMode, str], int] = {}
        for case in selected_cases:
            if case.case_id in requested and case.scenario_id:
                key = (case.mode, case.scenario_id)
                through[key] = max(through.get(key, 0), case.scenario_turn)
        selected_cases = [
            case for case in selected_cases
            if case.case_id in requested or (
                case.scenario_id and case.scenario_turn <= through.get((case.mode, case.scenario_id), 0)
            )
        ]
    if not selected_cases:
        qualifier = f" with id {case_id!r}" if case_id is not None else ""
        raise ValueError(f"No {selected_mode} live benchmark cases found{qualifier}")

    effective_batch_id = (batch_id or uuid4().hex).strip()
    if not effective_batch_id:
        raise ValueError("batch_id must not be empty")
    suite_started_at = datetime.now(UTC)
    suite_started = time.perf_counter()
    attempts: list[LiveBenchmarkAttempt] = []
    observer_errors: list[str] = []
    scenario_history: dict[tuple[int, str], list[tuple[LiveBenchmarkCase, LiveBenchmarkExecution | None]]] = {}

    for case in selected_cases:
        for attempt_index in range(1, repeats + 1):
            history_key = (attempt_index, case.scenario_id)
            effective_case = _case_with_scenario_history(
                case,
                scenario_history.get(history_key, []),
                attempt_index,
            )
            attempt_started_at = datetime.now(UTC)
            attempt_started = time.perf_counter()
            unavailable_reason = _unavailable_reason(
                effective_case,
                _available_tools_for_case(available_tools, effective_case),
            )
            execution: LiveBenchmarkExecution | None = None
            if unavailable_reason:
                evaluation = LiveBenchmarkEvaluation(
                    status=LiveBenchmarkStatus.SKIP,
                    reason=unavailable_reason,
                )
            else:
                try:
                    execution = await execute_case(effective_case)
                    if not isinstance(execution, LiveBenchmarkExecution):
                        raise TypeError(
                            "execute_case must return LiveBenchmarkExecution"
                        )
                    evaluation = evaluate_live_benchmark(effective_case, execution)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.exception(
                        "Live benchmark execution failed for %s attempt %s.",
                        effective_case.case_id,
                        attempt_index,
                    )
                    evaluation = LiveBenchmarkEvaluation(
                        status=LiveBenchmarkStatus.ERROR,
                        reason=f"{type(exc).__name__}: {exc}",
                    )
            attempt = LiveBenchmarkAttempt(
                batch_id=effective_batch_id,
                case=effective_case,
                attempt_index=attempt_index,
                evaluation=evaluation,
                started_at=attempt_started_at,
                latency_ms=_elapsed_ms(attempt_started),
                execution=execution,
            )
            attempts.append(attempt)
            if case.scenario_id:
                scenario_history.setdefault(history_key, []).append((case, execution))
            if on_attempt is not None:
                observer_task: asyncio.Future[None] = asyncio.ensure_future(
                    on_attempt(attempt)
                )
                try:
                    await asyncio.shield(observer_task)
                except asyncio.CancelledError:
                    await _finish_observer_after_cancellation(
                        observer_task,
                        attempt_id=attempt.attempt_id,
                    )
                    raise
                except Exception as exc:
                    observer_errors.append(
                        f"{attempt.attempt_id}: {type(exc).__name__}: {exc}"
                    )

    return LiveBenchmarkSuiteResult(
        batch_id=effective_batch_id,
        manifest_version=active_manifest.version,
        mode=selected_mode,
        attempts=tuple(attempts),
        started_at=suite_started_at,
        latency_ms=_elapsed_ms(suite_started),
        observer_errors=tuple(observer_errors),
    )


def _has_deliverable_image(
    answer: str,
    *,
    metrics: Mapping[str, int | str],
) -> bool:
    trusted_urls = _successful_image_provenance(metrics)
    for match in _MARKDOWN_IMAGE_RE.finditer(answer):
        url = match.group("url").rstrip(".,;:!?\"'")
        if url in trusted_urls or _has_image_path_suffix(url):
            return True
    ordinary_link_spans = tuple(match.span() for match in _MARKDOWN_LINK_RE.finditer(answer))
    for match in _RAW_URL_RE.finditer(answer):
        if any(start <= match.start() < end for start, end in ordinary_link_spans):
            continue
        url = match.group(0).rstrip(".,;:!?\"'")
        line_start = answer.rfind("\n", 0, match.start()) + 1
        line_end = answer.find("\n", match.end())
        if line_end < 0:
            line_end = len(answer)
        prefix = answer[line_start:match.start()]
        suffix = answer[match.end():line_end].strip()
        if prefix.strip() or _EVIDENCE_MARKERS_ONLY_RE.fullmatch(suffix) is None:
            continue
        if url in trusted_urls or _has_image_path_suffix(url):
            return True
    return False


def _has_image_path_suffix(url: str) -> bool:
    try:
        path = urlsplit(url).path.casefold()
    except ValueError:
        return False
    return path.endswith(_IMAGE_PATH_SUFFIXES)


def _successful_image_provenance(
    metrics: Mapping[str, int | str],
) -> frozenset[str]:
    steps = diagnostic_steps(metrics.get("_diagnostic_agent_steps_json"))
    urls: set[str] = set()
    for step in steps:
        if (
            not isinstance(step, dict)
            or step.get("tool_name") != IMAGE_SEARCH_TOOL_NAME
            or str(step.get("status", "")).casefold() != "ok"
        ):
            continue
        details = step.get("details")
        provenance = details.get("provenance") if isinstance(details, dict) else None
        if isinstance(provenance, list):
            urls.update(str(value).strip() for value in provenance if str(value).strip())
    return frozenset(urls)


def _available_tools_for_case(
    resolver: AvailableToolResolver | None,
    case: LiveBenchmarkCase,
) -> frozenset[str] | None:
    if resolver is None:
        return None
    resolved = resolver(case) if callable(resolver) else resolver
    if resolved is None:
        return None
    return frozenset(resolved)


def _unavailable_reason(
    case: LiveBenchmarkCase,
    available_tools: frozenset[str] | None,
) -> str:
    if available_tools is None:
        return ""
    missing = case.checks.required_capabilities - available_tools
    if missing:
        return "required tools unavailable: " + ", ".join(sorted(missing))
    any_tools = frozenset(case.checks.required_any_tools)
    if any_tools and any_tools.isdisjoint(available_tools):
        return "no acceptable grounding tool is available: " + ", ".join(
            sorted(any_tools)
        )
    return ""


def _attempt_numeric_metrics(
    attempts: Collection[LiveBenchmarkAttempt],
    *metric_names: str,
) -> list[float]:
    values: list[float] = []
    for attempt in attempts:
        execution = attempt.execution
        if execution is None:
            continue
        for metric_name in metric_names:
            value = numeric_metric(execution.metrics.get(metric_name))
            if value is not None:
                values.append(value)
                break
    return values


def _average_int(values: Collection[int | float]) -> int:
    return round(statistics.fmean(values)) if values else 0


def _average_float(values: Collection[int | float]) -> float:
    return round(statistics.fmean(values), 2) if values else 0.0


def _percentile(values: Collection[int | float], quantile: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = max(math.ceil(quantile * len(ordered)) - 1, 0)
    return round(ordered[index])


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def _elapsed_ms(started_at: float) -> int:
    return max(round((time.perf_counter() - started_at) * 1000), 0)


async def _finish_observer_after_cancellation(
    observer_task: asyncio.Future[None],
    *,
    attempt_id: str,
) -> None:
    """Keep a completed attempt's save alive through repeated task cancellation."""
    while not observer_task.done():
        try:
            await asyncio.shield(observer_task)
        except asyncio.CancelledError:
            if observer_task.done():
                break
            continue
        except Exception:
            break
    if observer_task.cancelled():
        LOGGER.error(
            "Live benchmark persistence was cancelled while saving %s.",
            attempt_id,
        )
        return
    try:
        observer_task.result()
    except Exception:
        LOGGER.exception(
            "Live benchmark persistence failed while cancelling %s.",
            attempt_id,
        )
