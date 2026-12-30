"""Paid, synthetic Discord memory evaluation. Does not start a bot or open its database."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
import math
import os
from pathlib import Path
from statistics import median

import httpx

from nycti_benchmarks.budget import BudgetStop, microdollars
from nycti_benchmarks.memory_cases import SCENES
from nycti_benchmarks.memory_eval import CONFIDENCE, RETRIEVAL_LIMIT, simulate_scene
from nycti_benchmarks.memory_provider import MemoryModelClient, RATES, Spending


def summarize(rows: list[dict]) -> dict:
    def score(batch):
        return {"passed": sum(not r["failures"] for r in batch), "total": len(batch)}

    calls = [c for row in rows for c in row.get("calls", ())]
    times = sorted(c["latency_ms"] for c in calls)
    return {
        "by_kind": {k: score([r for r in rows if r["kind"] == k]) for k in sorted({r["kind"] for r in rows} - {"blocked"})},
        "blocked": Counter(r["name"] for r in rows if r["kind"] == "blocked"),
        "by_repeat": {n: score([r for r in rows if r["repeat"] == n and r["kind"] not in {"control", "blocked"}])
                      for n in range(1, 4)},
        "failures": Counter(r["name"] for r in rows if r["failures"]),
        "calls": len(times), "timeouts": sum(c.get("error") == "timeout" for c in calls),
        "cost_micro_usd": sum(c.get("cost_micro_usd", 0) for c in calls),
        "median_ms": median(times), "p90_ms": times[math.ceil(0.90 * len(times)) - 1],
    }


async def compare(root: Path, cap: int) -> None:
    keys = {key: os.environ.get(key, "").strip() for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")}
    if not all(keys.values()):
        raise BudgetStop("Both API keys must be supplied via the environment.")
    root.mkdir(parents=True, exist_ok=False)
    records: list[dict] = []
    models = list(RATES)
    with (root / "ledger.jsonl").open("x") as ledger, (root / "traces.jsonl").open("x") as traces:
        spend = Spending(ledger, cap)
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as http:
            for repeat in range(3):
                for index, scene in enumerate((*SCENES, "consolidation")):
                    # Each model goes first, second and third once for every scene.
                    offset = (repeat + index) % len(models)
                    for model in models[offset:] + models[:offset]:
                        client = MemoryModelClient(http, keys, spend)
                        info = dict(repeat=repeat + 1, scene=scene, model=model)
                        try:
                            observations = await simulate_scene(scene, model, client)
                        except BaseException:
                            print(json.dumps({**info, "interrupted": True, "calls": client.calls}), file=traces, flush=True)
                            raise
                        for event in observations:
                            row = {**info, **event}
                            records.append(row)
                            print(json.dumps(row, ensure_ascii=False), file=traces, flush=True)
                        print(f"{repeat + 1}/3 {scene} {model}: {len(client.calls)} calls, "
                              f"{sum(bool(e['failures']) for e in observations)} misses; "
                              f"total USD {spend.settled / 1e6:.5f} + {spend.held / 1e6:.5f} held", flush=True)
    results = {
        "confidence": CONFIDENCE, "retrieval_limit": RETRIEVAL_LIMIT, "effort": "medium",
        "cap_micro_usd": cap, "estimated_micro_usd": spend.settled, "unresolved_micro_usd": spend.held,
        "models": {model: summarize([r for r in records if r["model"] == model]) for model in models},
    }
    with (root / "results.json").open("x") as out:
        print(json.dumps(results, indent=2), file=out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-usd", required=True, type=microdollars, help="Shared, approved ceiling for this run.")
    parser.add_argument("--output", required=True, type=Path, help="New directory for results, ledger and raw traces.")
    args = parser.parse_args()
    try:
        asyncio.run(compare(args.output, args.max_usd))
    except BudgetStop as exc:
        raise SystemExit(str(exc)) from None
