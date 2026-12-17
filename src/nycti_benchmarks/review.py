"""Read-only, score-blind review of saved synthetic Discord attempts. No model calls."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def review_cards(path: Path) -> list[dict]:
    _, fence, body = path.read_text(encoding="utf-8").partition("```json\n")
    if not fence or not body.rstrip().endswith("```"):
        raise ValueError("Expected a complete benchmark traces.md file")
    rows = json.loads(body.rstrip()[:-3])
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("traces", type=Path)
    for card in review_cards(parser.parse_args().traces):
        print(json.dumps(card, ensure_ascii=False))
