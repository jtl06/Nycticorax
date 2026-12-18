"""Review or rescore saved synthetic Discord attempts without making model calls."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def _read(path: Path) -> list[dict]:
    _, fence, body = path.read_text(encoding="utf-8").partition("```json\n")
    if not fence or not body.rstrip().endswith("```"):
        raise ValueError("Expected a complete benchmark traces.md file")
    return json.loads(body.rstrip()[:-3])


def review_cards(path: Path) -> list[dict]:
    rows = _read(path)
    cards = []
    # Keep each repeat together. Use source row numbers instead of revealing case names.
    for index, row in sorted(enumerate(rows, 1), key=lambda pair: pair[1]["attempt_index"]):
        outcomes = row["metrics"].get("_diagnostic_tool_fixtures_json", [])
        if not isinstance(outcomes, list):
            raise ValueError(f"Cannot decode tool evidence for trace row {index}")
        cards.append({
            "trace_row": index,
            "context": row["fixture_context"],
            "discord": row["synthetic_discord"],
            "prompt": row["prompt"],
            "tool_evidence": outcomes,
            "answer": row["answer"],
            "channel_content": row.get("channel_content"),
        })
    return cards


def rescore(path: Path, manifest_path: Path) -> dict:
    """Change only checks, not requests, answers, timing, recorded errors or evidence."""
    from nycti_benchmarks.contracts import LiveBenchmarkExecution
    from nycti_benchmarks.suite import evaluate_live_benchmark, load_live_benchmark_manifest

    manifest = load_live_benchmark_manifest(manifest_path)
    results = []
    for index, row in enumerate(_read(path), 1):
        case = manifest.get_case(row["case_id"])
        if (case.prompt != row["prompt"] or case.scenario_id != row["scenario_id"]
                or case.scenario_turn != row["scenario_turn"] or case.scenario_minute != row.get("scenario_minute")
                or case.scenario_reply_turn != row["scenario_reply_turn"]
                or case.discord.requester != row["synthetic_discord"]["requester"]):
            raise ValueError(f"Different request for {case.case_id} at row {index}")
        original = status = row["status"]
        failures: list[str] = []
        if original in ("pass", "fail"):
            metrics = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in row["metrics"].items()}
            grade = evaluate_live_benchmark(case, LiveBenchmarkExecution(
                row["answer"], metrics, channel_content=row.get("channel_content"),
            ))
            status = grade.status.value
            failures = [check.check_id for check in grade.checks if not check.passed]
        results.append({"row": index, "id": case.case_id, "repeat": row["attempt_index"],
                        "original": original, "status": status, "failed_checks": failures})
    return {"manifest": manifest.version, "attempts": len(results),
            "passed": sum(r["status"] == "pass" for r in results), "rows": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("traces", type=Path)
    parser.add_argument("--rescore-with", type=Path, metavar="MANIFEST")
    args = parser.parse_args()
    if args.rescore_with:
        print(json.dumps(rescore(args.traces, args.rescore_with), indent=2))
    else:
        for card in review_cards(args.traces):
            print(json.dumps(card, ensure_ascii=False))
