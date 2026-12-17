from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from nycti.chat.contracts import EvidenceMode
from nycti_benchmarks.artifacts import write_reports
from nycti_benchmarks.budget import BudgetStop, capped_fable_agent, microdollars
from nycti_benchmarks.contracts import LiveBenchmarkAttempt, LiveBenchmarkMode, LiveBenchmarkSuiteResult
from nycti_benchmarks.suite import load_live_benchmark_manifest
from nycti_benchmarks.discord_context import run_agent_suite
from nycti_benchmarks.baseline import (
    compare_live_benchmark_baseline,
    load_live_benchmark_baseline,
    write_live_benchmark_baseline,
)
from nycti.runtime import isolated_agent


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Nycti's isolated real-model benchmark suite locally.")
    parser.add_argument("--mode", choices=list(LiveBenchmarkMode), default=LiveBenchmarkMode.ALL.value)
    parser.add_argument("--evidence-mode", choices=list(EvidenceMode), default=EvidenceMode.CITED,
                        help="Use internal for normal Discord answers, cited for citation-contract checks.")
    parser.add_argument("--case-id", action="append", dest="case_ids", help="Repeat to run a focused group.")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--model", help="Foreground model override for A/B runs.")
    parser.add_argument("--reasoning-effort", choices=("minimal", "low", "medium", "high"))
    parser.add_argument("--service-tier", choices=("default", "fast", "priority"))
    parser.add_argument("--fable-budget-usd", type=microdollars, action="append", metavar="USD",
                        help="Hard aggregate cap for text fixtures on fable-low-fast only. Requires --ledger.")
    parser.add_argument("--ledger", type=Path, action="append", metavar="PATH",
                        help="Dedicated SQLite budget file. Reuse the same path and cap after interruption.")
    latest = Path("benchmarks/results/latest")
    parser.add_argument("--results", type=Path, default=latest / "results.md")
    parser.add_argument("--traces", type=Path, default=latest / "traces.md")
    baseline = parser.add_mutually_exclusive_group()
    baseline.add_argument("--write-baseline", type=Path, help="Save a machine-readable baseline.")
    baseline.add_argument("--compare-baseline", type=Path, help="Check quality and sampled latency for regressions.")
    parser.add_argument("--latency-tolerance-percent", type=float, default=15.0,
                        help="Allowed avg/p90 latency increase (default: 15).")
    args = parser.parse_args()
    if not 0 <= args.latency_tolerance_percent <= 200:
        parser.error("--latency-tolerance-percent must be between 0 and 200")
    try:
        passed = asyncio.run(_run(args))
    except BudgetStop as exc:
        parser.error(str(exc))
    if not passed:
        raise SystemExit(1)


async def _run(args: argparse.Namespace) -> bool:
    manifest = load_live_benchmark_manifest()
    paths = [p.resolve() for p in (args.results, args.traces, args.write_baseline, args.compare_baseline) if p]
    if len(paths) != len(set(paths)):
        raise ValueError("Use distinct files for results, traces and both baselines")
    baseline = load_live_benchmark_baseline(args.compare_baseline) if args.compare_baseline else None
    if args.fable_budget_usd or args.ledger:
        if len(args.fable_budget_usd or []) != 1 or len(args.ledger or []) != 1:
            raise BudgetStop("Supply --fable-budget-usd and --ledger exactly once together.")
        if args.mode != LiveBenchmarkMode.FIXTURES or any(
            option is not None for option in (args.model, args.reasoning_effort, args.service_tier)
        ):
            raise BudgetStop("Capped Fable requires --mode fixtures and no model, effort or tier overrides.")
        runtime = capped_fable_agent(
            args.fable_budget_usd[0], args.ledger[0], manifest=manifest, case_ids=args.case_ids, outputs=paths,
        )
    else:
        runtime = isolated_agent(
            model=args.model, reasoning_effort=args.reasoning_effort, service_tier=args.service_tier,
        )
    attempts: list[LiveBenchmarkAttempt] = []

    async def retain(attempt: LiveBenchmarkAttempt) -> None:
        attempts.append(attempt)

    try:
        async with runtime as agent:
            result = await run_agent_suite(
                agent, manifest, mode=args.mode, case_id=args.case_ids, repeats=args.repeats,
                evidence_mode=EvidenceMode(args.evidence_mode), on_attempt=retain if args.fable_budget_usd else None,
            )
    except BudgetStop:
        if attempts:
            # Do not discard completed paid attempts or present a partial run as a baseline.
            partial = LiveBenchmarkSuiteResult(
                attempts[0].batch_id, manifest.version, LiveBenchmarkMode(args.mode), tuple(attempts),
                attempts[0].started_at, sum(a.latency_ms for a in attempts), ("Incomplete: budget guard stopped run",),
            )
            write_reports(partial, results=args.results, traces=args.traces)
        raise
    write_reports(result, results=args.results, traces=args.traces)
    comparison_passed = True
    if args.write_baseline:
        write_live_benchmark_baseline(args.write_baseline, result)
        print(f"baseline_written={args.write_baseline}")
    if baseline is not None:
        comparison = compare_live_benchmark_baseline(
            result,
            baseline,
            latency_tolerance=args.latency_tolerance_percent / 100,
        )
        comparison_passed = comparison.passed
        print("baseline_comparison=" + ("pass" if comparison.passed else "fail"))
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
    return result.passed and comparison_passed


if __name__ == "__main__":
    main()
