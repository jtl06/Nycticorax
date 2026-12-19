"""Local reports for paid experiments. Keep complete attempts, including successful outliers."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess

from nycti_benchmarks.contracts import LiveBenchmarkSuiteResult
from nycti_benchmarks.reporting import format_live_benchmark_batch_report


def write_reports(result: LiveBenchmarkSuiteResult, *, results: Path, traces: Path) -> None:
    if results.resolve() == traces.resolve():
        raise ValueError("Results and traces require distinct files")
    revision = _revision()
    _write_raw_traces(traces, result, revision)
    _write_results(results, result, revision)


def _write_results(path: Path, result: LiveBenchmarkSuiteResult, revision: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    captured = datetime.now(timezone.utc).isoformat()
    header = (
        "# Benchmark Results\n\n"
        f"Revision: `{revision}`\n"
        f"Captured: `{captured}`\n"
        "Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and "
        "canaries use configured live providers.\n\n"
    )
    path.write_text(header + format_live_benchmark_batch_report(result), encoding="utf-8")


def _write_raw_traces(path: Path, result: LiveBenchmarkSuiteResult, revision: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_attempts: list[dict[str, object]] = []
    charts: dict[str, bytes] = {}
    for attempt in result.attempts:
        execution = attempt.execution
        files = {}
        if execution and execution.chart_pngs:
            # Identical renders across repeats share the exact same PNG.
            files = {f"chart-{sha256(png).hexdigest()[:16]}.png": png for png in execution.chart_pngs}
            charts.update(files)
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
                "scenario_minute": attempt.case.scenario_minute,
                "fixture_context": asdict(attempt.case.context),
                "synthetic_discord": asdict(attempt.case.discord),
                "image_fixture": attempt.case.image_fixture,
                "answer": execution.answer if execution is not None else "",
                "channel_content": execution.channel_content if execution is not None else None,
                **({"chart_files": list(files)} if files else {}),
                "evaluation_reason": attempt.evaluation.reason,
                "checks": [asdict(check) for check in attempt.evaluation.checks],
                "metrics": metrics,
            }
        )
    body = json.dumps(raw_attempts, ensure_ascii=False, indent=2, default=str)
    path.write_text(
        "# Benchmark Result Traces\n\n"
        f"Revision: `{revision}`\n"
        f"Batch: `{result.batch_id}`\n"
        f"Manifest: `{result.manifest_version}`\n"
        f"Attempts: `{len(raw_attempts)}`\n\n"
        "Raw attempt dump from the isolated runner:\n\n"
        f"```json\n{body}\n```\n",
        encoding="utf-8",
    )
    for name, png in charts.items():
        target = path.parent / name
        if not target.exists() or target.read_bytes() != png:
            with target.open("xb") as dest:
                dest.write(png)


def _revision() -> str:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=Path(__file__).parent, stderr=subprocess.DEVNULL, text=True,
        ).strip()

    try:
        commit = git("rev-parse", "--short", "HEAD")
        return f"{commit} + working tree" if git("status", "--porcelain") else commit
    except (OSError, subprocess.CalledProcessError):
        # An installed wheel may have neither a .git directory nor a git executable.
        return "unversioned"
