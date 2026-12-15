from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
import subprocess

from nycti.discord.live_benchmarks import format_live_benchmark_batch_report
from nycti.live_benchmarks import (
    LiveBenchmarkMode,
    load_live_benchmark_manifest,
    run_live_benchmark_suite,
)
from nycti.live_benchmark_discord import execute_benchmark_case
from nycti.live_benchmark_baseline import (
    compare_live_benchmark_baseline,
    load_live_benchmark_baseline,
    write_live_benchmark_baseline,
)
from nycti.runtime import isolated_agent


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Nycti's isolated real-model benchmark suite locally."
    )
    parser.add_argument(
        "--mode",
        choices=[mode.value for mode in LiveBenchmarkMode],
        default=LiveBenchmarkMode.ALL.value,
    )
    parser.add_argument(
        "--case-id",
        action="append",
        dest="case_ids",
        help="Run one case; repeat this option to run a focused group.",
    )
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument(
        "--model",
        help="Optional foreground model override for A/B runs.",
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=("minimal", "low", "medium", "high"),
        help="Optional foreground reasoning-effort override.",
    )
    parser.add_argument(
        "--service-tier",
        choices=("default", "fast", "priority"),
        help="Optional OpenAI service-tier override.",
    )
    parser.add_argument("--results", type=Path, default=Path("benchmarkresults.md"))
    parser.add_argument(
        "--traces",
        type=Path,
        default=Path("benchmarkresult_traces.md"),
    )
    parser.add_argument(
        "--write-baseline",
        type=Path,
        help="Write a machine-readable baseline from this run.",
    )
    parser.add_argument(
        "--compare-baseline",
        type=Path,
        help="Fail when quality or sufficiently sampled aggregate latency regresses.",
    )
    parser.add_argument(
        "--latency-tolerance-percent",
        type=float,
        default=15.0,
        help="Allowed avg/p90 latency increase when comparing a baseline (default: 15).",
    )
    args = parser.parse_args()
    if args.write_baseline and args.compare_baseline:
        parser.error("--write-baseline and --compare-baseline cannot be used together")
    if not 0 <= args.latency_tolerance_percent <= 200:
        parser.error("--latency-tolerance-percent must be between 0 and 200")
    passed = asyncio.run(_run(args))
    if not passed:
        raise SystemExit(1)


async def _run(args: argparse.Namespace) -> bool:
    manifest = load_live_benchmark_manifest()
    if args.case_ids:
        requested_case_ids = set(args.case_ids)
        unknown_case_ids = requested_case_ids.difference(
            case.case_id for case in manifest.cases
        )
        if unknown_case_ids:
            raise ValueError(
                "Unknown benchmark case(s): " + ", ".join(sorted(unknown_case_ids))
            )
        selected = [case for case in manifest.cases if case.case_id in requested_case_ids]
        requested_case_ids.update(
            case.case_id
            for case in manifest.cases
            for target in selected
            if target.scenario_id
            and case.scenario_id == target.scenario_id
            and case.scenario_turn <= target.scenario_turn
        )
        manifest = replace(
            manifest,
            cases=tuple(
                case for case in manifest.cases if case.case_id in requested_case_ids
            ),
        )
    async with isolated_agent(
        model=args.model, reasoning_effort=args.reasoning_effort, service_tier=args.service_tier,
    ) as agent:
        result = await run_live_benchmark_suite(
            execute_case=partial(execute_benchmark_case, agent, manifest),
            manifest=manifest,
            mode=args.mode,
            repeats=args.repeats,
        )
        _write_results(args.results, result)
        _write_raw_traces(args.traces, result)
        comparison_passed = True
        if args.write_baseline:
            write_live_benchmark_baseline(args.write_baseline, result)
            print(f"baseline_written={args.write_baseline}")
        if args.compare_baseline:
            comparison = compare_live_benchmark_baseline(
                result,
                load_live_benchmark_baseline(args.compare_baseline),
                latency_tolerance=args.latency_tolerance_percent / 100,
            )
            comparison_passed = comparison.passed
            print(
                "baseline_comparison="
                + ("pass" if comparison.passed else "fail")
            )
            for failure in comparison.failures:
                print(f"baseline_regression={failure}")
            for notice in comparison.notices:
                print(f"baseline_note={notice}")
        print(
            f"batch={result.batch_id} attempts={len(result.attempts)} "
            f"pass={result.count('pass')} fail={result.count('fail')} "
            f"error={result.count('error')} skip={result.count('skip')} "
            f"runtime_s={result.latency_ms / 1000:.1f}"
        )
        return comparison_passed


def _write_results(path: Path, result) -> None:  # type: ignore[no-untyped-def]
    captured = datetime.now(timezone.utc).isoformat()
    header = (
        "# Benchmark Results\n\n"
        f"Revision: `{_revision()}`\n"
        f"Captured: `{captured}`\n"
        "Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and "
        "canaries use configured live providers.\n\n"
    )
    path.write_text(header + format_live_benchmark_batch_report(result), encoding="utf-8")


def _write_raw_traces(path: Path, result) -> None:  # type: ignore[no-untyped-def]
    raw_attempts: list[dict[str, object]] = []
    for attempt in result.attempts:
        execution = attempt.execution
        metrics = dict(execution.metrics) if execution is not None else {}
        for key in tuple(metrics):
            if key.startswith("_diagnostic_") and key.endswith("_json"):
                try:
                    metrics[key] = json.loads(str(metrics[key]))
                except json.JSONDecodeError:
                    pass
        raw_attempts.append(
            {
                "batch_id": result.batch_id,
                "manifest_version": result.manifest_version,
                "case_id": attempt.case.case_id,
                "attempt_index": attempt.attempt_index,
                "status": attempt.status.value,
                "latency_ms": attempt.latency_ms,
                "prompt": attempt.case.prompt,
                "description": attempt.case.description,
                "scenario_id": attempt.case.scenario_id,
                "scenario_turn": attempt.case.scenario_turn,
                "scenario_reply_turn": attempt.case.scenario_reply_turn,
                "fixture_context": asdict(attempt.case.context),
                "synthetic_discord": asdict(attempt.case.discord),
                "image_fixture": attempt.case.image_fixture,
                "answer": execution.answer if execution is not None else "",
                "evaluation_reason": attempt.evaluation.reason,
                "checks": [asdict(check) for check in attempt.evaluation.checks],
                "metrics": metrics,
            }
        )
    body = json.dumps(raw_attempts, ensure_ascii=False, indent=2, default=str)
    path.write_text(
        "# Benchmark Result Traces\n\n"
        f"Revision: `{_revision()}`\n"
        f"Batch: `{result.batch_id}`\n"
        f"Manifest: `{result.manifest_version}`\n"
        f"Attempts: `{len(raw_attempts)}`\n\n"
        "Raw attempt dump from the isolated runner:\n\n"
        f"```json\n{body}\n```\n",
        encoding="utf-8",
    )


def _revision() -> str:
    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return f"{commit} + working tree" if dirty else commit


if __name__ == "__main__":
    main()
