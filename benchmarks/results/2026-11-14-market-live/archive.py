import collections
from datetime import datetime, timezone
import importlib.util
import json
import sys
from pathlib import Path
from nycti.live_benchmarks import (
    load_live_benchmark_manifest, LiveBenchmarkAttempt, LiveBenchmarkExecution,
    LiveBenchmarkSuiteResult, LiveBenchmarkMode, evaluate_live_benchmark,
)
ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "benchmarks/results/2026-11-14-market-live"
manifest = load_live_benchmark_manifest()
canary = "--canary" in sys.argv
phase = "canary-completed" if canary else "before"
rows = [json.loads(line) for line in (OUT / ("canary-executions.jsonl" if canary else "executions.jsonl")).read_text().splitlines()]
counts = collections.Counter()
now = datetime.now(timezone.utc)
attempts = []
for row in rows:
    case = manifest.get_case(row["case_id"])
    counts[case.case_id] += 1
    execution = LiveBenchmarkExecution(answer=row["answer"], metrics=row["metrics"])
    attempts.append(LiveBenchmarkAttempt(batch_id=phase + "-interrupted", case=case,
        attempt_index=counts[case.case_id], evaluation=evaluate_live_benchmark(case, execution),
        started_at=now, latency_ms=int(row["metrics"].get("end_to_end_ms", 0)), execution=execution))
result = LiveBenchmarkSuiteResult(batch_id=phase + "-interrupted",
    manifest_version=manifest.version, mode=LiveBenchmarkMode.CANARIES if canary else LiveBenchmarkMode.FIXTURES, attempts=tuple(attempts),
    started_at=now, latency_ms=sum(a.latency_ms for a in attempts))
spec = importlib.util.spec_from_file_location("runner", ROOT / "scripts/run_live_benchmarks.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
runner._write_results(OUT / f"{phase}-results.md", result)
runner._write_raw_traces(OUT / f"{phase}-traces.md", result)
print("before_completed", len(attempts), "pass", result.count("pass"), "fail", result.count("fail"))
