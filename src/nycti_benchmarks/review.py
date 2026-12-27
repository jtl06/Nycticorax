"""Review or rescore saved synthetic Discord attempts without making model calls."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from random import Random


def _read(path: Path) -> list[dict]:
    _, fence, body = path.read_text(encoding="utf-8").partition("```json\n")
    if not fence or not body.rstrip().endswith("```"):
        raise ValueError("Expected a complete benchmark traces.md file")
    return json.loads(body.rstrip()[:-3])


def _card(row: dict, index: int) -> dict:
    outcomes = row["metrics"].get("_diagnostic_tool_fixtures_json", [])
    if not isinstance(outcomes, list):
        raise ValueError(f"Cannot decode tool evidence for trace row {index}")
    return {
        "context": row["fixture_context"], "discord": row["synthetic_discord"],
        "prompt": row["prompt"], "tool_evidence": outcomes,
        "answer": row["answer"], "channel_content": row.get("channel_content"),
    }


def review_cards(path: Path) -> list[dict]:
    # Keep each repeat together. Use source row numbers instead of revealing case names.
    return [{"trace_row": index, **_card(row, index)}
            for index, row in sorted(enumerate(_read(path), 1), key=lambda pair: pair[1]["attempt_index"])]


def _index(path: Path) -> dict[tuple[int, str], tuple[int, dict]]:
    rows = {}
    for i, row in enumerate(_read(path), 1):
        key = row["attempt_index"], row["case_id"]
        if key in rows or row["status"] not in {"pass", "fail"}:
            raise ValueError(f"Duplicate or incomplete turn at {path}:{i}")
        rows[key] = (i, row)
    return rows


def _inputs(row: dict, previous: set[str]) -> tuple:
    # An earlier generated reply can differ. Fixed messages (including seeded bot text) cannot.
    discord = row["synthetic_discord"]

    def history(where: str) -> list[dict]:
        return [{"author": "Nycti", "minutes_ago": msg["minutes_ago"]}
                if msg["author"] == "Nycti" and msg["content"] in previous else msg
                for msg in discord[where]]

    return (row["manifest_version"], row["scenario_turn"], row["scenario_id"], row["scenario_reply_turn"],
            row.get("scenario_minute"), row["prompt"], row["fixture_context"], row.get("image_fixture"),
            row["metrics"].get("benchmark_evidence_mode"), discord["requester"],
            history("recent_messages"), history("reply_chain"))


def review_pairs(path: Path, against: Path, *, reveal: bool = False) -> list[dict]:
    """Compare whole conversations, with stable blind sides for each scenario and repeat."""
    first, second = _index(path), _index(against)
    if not first or first.keys() != second.keys():
        raise ValueError("Need identical nonempty sets of cases and repeats")
    pairs: list[dict] = []
    prior: dict[tuple[int, str], tuple[set[str], set[str]]] = {}
    for key in sorted(first, key=lambda k: (k[0], first[k][1]["scenario_id"] or k[1], first[k][1]["scenario_turn"])):
        (i, left), (j, right) = first[key], second[key]
        group = key[0], left["scenario_id"] or key[1]
        a, b = prior.setdefault(group, (set(), set()))
        if _inputs(left, a) != _inputs(right, b):
            raise ValueError(f"Different inputs for {key}")
        a.add((left.get("channel_content") or left["answer"])[:4000])
        b.add((right.get("channel_content") or right["answer"])[:4000])
        sides = [(1, i, left), (2, j, right)]
        Random(repr(group)).shuffle(sides)
        pair: dict = {"pair": len(pairs) + 1}
        for label, (source, index, row) in zip(("A", "B"), sides, strict=True):
            pair[label] = ({"source": source, "trace_row": index, "case": key[1], "repeat": key[0],
                            "model": row["metrics"].get("active_chat_model"), "status": row["status"]}
                           if reveal else _card(row, index))
        pairs.append(pair)
    return pairs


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
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--rescore-with", type=Path, metavar="MANIFEST")
    group.add_argument("--against", type=Path, metavar="TRACES", help="Blind A/B review of matching archived turns.")
    parser.add_argument("--reveal", action="store_true", help="Show the A/B source key instead of answers.")
    args = parser.parse_args()
    if args.reveal and not args.against:
        parser.error("--reveal requires --against")
    if args.rescore_with:
        print(json.dumps(rescore(args.traces, args.rescore_with), indent=2))
    else:
        cards = (review_pairs(args.traces, args.against, reveal=args.reveal) if args.against
                 else review_cards(args.traces))
        for card in cards:
            print(json.dumps(card, ensure_ascii=False))
