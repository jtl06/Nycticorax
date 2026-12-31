"""Recompute the dated search report from private responses; never calls a provider."""
import csv
import hashlib
import json
import math
import re
from statistics import mean, median
from urllib.parse import urlsplit

from nycti.tavily.formatting import _search_snippet
from run import ARMS, CASES, HERE, PRIVATE, payload, plan

# Dollar figures at the precision reported in cases.json, in billions except per-share values.
FIGURES = {
    "mu-results": ("63.61", "39.93"), "mu-guide": ("68", "43.5"), "avgo": ("22.3", "38.7"),
    "nvda": ("115.8", "2.68"), "orcl": ("22.1", "2.04"), "amd": ("13.4", "2.09"),
}


def excerpt(hit, width):
    content = " ".join((hit.get("content") or " ".join(hit.get("highlights", []))).split())
    snippet = _search_snippet(content, limit=180) if width == 180 else content[:width]
    return hit.get("title", "") + " " + snippet


def matched(figure, text):
    suffix = r"0*" if "." in figure else r"(?:\.0+)?"
    return re.search(r"(?<![\d.])" + re.escape(figure) + suffix + r"(?!\d|\.\d|\s*%)", text) is not None


def evidence(case, hits, width, limit=3):
    """Count literal target values across results, not model accuracy or unit inference."""
    return sum(any(matched(number, excerpt(h, width)) for h in hits[:limit]) for number in FIGURES[case])


def main():
    source = PRIVATE / "traces.jsonl"
    traces = [json.loads(s) for s in source.read_text().splitlines()]
    ledger = [json.loads(s) for s in (PRIVATE / "ledger.jsonl").read_text().splitlines()]
    with (HERE / "review.csv").open() as f:
        review = {r["qid"]: r for r in csv.DictReader(f)}
    assert len(traces) == len(ledger) == 108 and len(review) == 36
    assert len({r["response"].get("requestId") or r["response"]["request_id"] for r in traces}) == 108
    assert sum(r["exa_milli_usd"] for r in ledger) == 252
    assert sum(r["tavily_credits"] for r in ledger) == 72
    by_id = {}
    attempts = []
    for i, (row, hold, (qid, arm, query)) in enumerate(zip(traces, ledger, plan(), strict=True)):
        assert all(row[k] == v for k, v in hold.items())
        assert (row["id"], row["qid"], row["arm"], row["query"]) == (i, qid, arm, query)
        assert row["request"] == payload(arm, query) and row["status"] == 200
        data = row["response"]
        if arm == "exa":
            assert data["costDollars"]["total"] == 0.007
        else:
            assert data["usage"]["credits"] == 1
        hits = by_id[qid, arm] = data["results"]
        assert len(hits) == 5
        case = qid[:-1]
        rank = int(review[qid][arm + "_rank"])
        obs = dict(qid=qid, arm=arm, ms=row["ms"], first_qualifying_rank=rank,
                   domains=[urlsplit(x["url"]).hostname for x in hits])
        if case in FIGURES:
            obs.update(figures_180=evidence(case, hits, 180), figures_600=evidence(case, hits, 600),
                       figures_raw=evidence(case, hits, None), figures_all_five=evidence(case, hits, None, 5))
        attempts.append(obs)

    result = dict(trace_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                  first_utc=traces[0]["utc"], last_start_utc=traces[-1]["utc"],
                  exa_starter_milli_usd=252, tavily_free_credits=72, arms={}, paired={})
    for arm in ARMS:
        trials = [x for x in attempts if x["arm"] == arm]
        times = sorted(x["ms"] for x in trials)
        stats = result["arms"][arm] = dict(n=len(times), median_ms=median(times), mean_ms=round(mean(times), 1),
                                           p90_ms=times[math.ceil(.9 * len(times)) - 1], max_ms=max(times))
        stats["hits_per_variant"] = [
            sum(0 < t["first_qualifying_rank"] <= 3 for t in trials if t["qid"].endswith(variant))
            for variant in ("1", "2", "3")
        ]
        for label in ("Earnings", "News"):
            cases = {c["id"] for c in CASES if c["group"] == label}
            rows = [x for x in trials if x["qid"][:-1] in cases]
            group = stats[label] = dict(n=len(rows), first=sum(x["first_qualifying_rank"] == 1 for x in rows),
                                        top3=sum(0 < x["first_qualifying_rank"] <= 3 for x in rows),
                                        top5=sum(x["first_qualifying_rank"] > 0 for x in rows))
            if label == "Earnings":
                for name in ("figures_180", "figures_600", "figures_raw", "figures_all_five"):
                    group[name] = sum(x[name] == 2 for x in rows)
    elapsed = {(x["qid"], x["arm"]): x["ms"] for x in attempts}
    for a, b in (("exa", "basic"), ("exa", "live"), ("live", "basic")):
        diffs = [elapsed[q, a] - elapsed[q, b] for q in review]
        result["paired"][a + "_vs_" + b] = dict(faster=sum(t < 0 for t in diffs), median_delta_ms=median(diffs))
    for n in (1, 3, 5):
        result["paired"][f"identical_tavily_top{n}_urls"] = sum(
            [x["url"] for x in by_id[q, "basic"][:n]] == [x["url"] for x in by_id[q, "live"][:n]] for q in review)
    print(json.dumps(result, indent=2))
    (HERE / "results.json").write_text(json.dumps({**result, "attempts": attempts}, indent=2) + "\n")


if __name__ == "__main__":
    main()
