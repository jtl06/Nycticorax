"""Dated search-only comparison. No bot, Discord, model calls or live queries by default."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import time

from dotenv import dotenv_values
import httpx

HERE = Path(__file__).resolve().parent
PRIVATE = HERE.parents[2] / ".local/maintenance" / HERE.name
CASES = json.loads((HERE / "cases.json").read_text())
ARMS = ("basic", "live", "exa")


def plan():
    """Three queries per scenario. Rotate first place and counterbalance the two Tavily treatments."""
    for variant in range(3):
        for i, case in enumerate(CASES):
            order = ARMS if i % 2 == 0 else ARMS[::-1]
            start = (variant + i // 2) % 3
            for arm in order[start:] + order[:start]:
                yield case["id"] + str(variant + 1), arm, case["queries"][variant]


def payload(arm, query):
    if arm == "exa":
        return {"type": "auto", "query": query, "numResults": 5, "contents": {"highlights": True}}
    return {"query": query, "search_depth": "basic", "max_results": 5, "include_answer": False,
            "include_raw_content": False, "include_images": False, "include_usage": True,
            **({"max_age_hours": 0} if arm == "live" else {})}


def tavily_remaining(http, key):
    resp = http.get("https://api.tavily.com/usage", headers={"Authorization": "Bearer " + key})
    resp.raise_for_status()
    data = resp.json()
    account = data["account"]
    if (account["current_plan"] != "Researcher" or account["plan_limit"] != 1000
            or account.get("paygo_limit") not in (0, None) or account["paygo_usage"]):
        raise SystemExit("Tavily is not on the expected free-only plan.")
    key_info = data["key"]
    remaining = account["plan_limit"] - account["plan_usage"]
    if key_info.get("limit") is not None:
        remaining = min(remaining, key_info["limit"] - key_info["usage"])
    print("Tavily credits remaining:", remaining, flush=True)
    return remaining


def append(stream, obj):
    print(json.dumps(obj, ensure_ascii=False, allow_nan=False), file=stream, flush=True)
    os.fsync(stream.fileno())


def run(http, keys, limit, out):
    schedule = list(plan())
    if (len(schedule) != 108 or len({q for _, _, q in schedule}) != 36
            or any(sum(a == arm for _, a, _ in schedule) != 36 for arm in ARMS)):
        raise SystemExit("Expected 36 questions x 3 arms.")
    journal = out / "ledger.jsonl"
    traces = out / "traces.jsonl"
    with journal.open("a+") as ledger, traces.open("a+") as raw:
        fcntl.flock(ledger, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger.seek(0)
        raw.seek(0)
        prior = [json.loads(line) for line in ledger]
        recorded = [json.loads(line) for line in raw]
        if len(recorded) != len(prior) or any(
            (r["qid"], r["arm"], r["query"]) != schedule[i] or recorded[i]["id"] != i
            or recorded[i]["request"] != payload(r["arm"], r["query"])
            for i, r in enumerate(prior)
        ):
            raise SystemExit("Unresolved reservation or plan drift. Review, do not retry.")
        if len(prior) >= limit * 3:
            print("Matching trials already reserved. No new calls.")
            return
        needed = sum(arm != "exa" for _, arm, _ in schedule[len(prior):])
        if tavily_remaining(http, keys["tavily"]) < needed + 10:
            raise SystemExit("Insufficient free credit headroom.")
        for i in range(len(prior), limit * 3):
            qid, arm, query = schedule[i]
            provider = "exa" if arm == "exa" else "tavily"
            url = "https://api.exa.ai/search" if arm == "exa" else "https://api.tavily.com/search"
            headers = {"Authorization": "Bearer " + keys[provider]}
            body = payload(arm, query)
            # Each of 36 Auto calls reserves $0.007 of Starter credit; each of 72 Basic calls one credit.
            receipt = dict(id=i, qid=qid, arm=arm, query=query, utc=datetime.now(timezone.utc).isoformat(),
                           exa_milli_usd=7 if arm == "exa" else 0, tavily_credits=int(arm != "exa"))
            append(ledger, receipt)
            t = time.perf_counter()
            try:
                response = http.post(url, headers=headers, json=body)
                ms = round(1000 * (time.perf_counter() - t))
                status = response.status_code
                if any(key in response.text for key in keys.values()):
                    raise SystemExit("Credential in response. Not logging it, stopping.")
                data = response.json()
            except httpx.TransportError as exc:
                ms = round(1000 * (time.perf_counter() - t))
                status, data = 0, {"transport_error": type(exc).__name__}
            except ValueError:
                data = {"error": "non-JSON response"}
            append(raw, {**receipt, "request": body, "ms": ms, "status": status, "response": data})
            cost = (data.get("costDollars") or {}).get("total") if arm == "exa" else (data.get("usage") or {}).get("credits")
            print(i + 1, qid, arm, status, ms, len(data.get("results", [])), cost, flush=True)
            if status not in (0, 200, 434, 500, 502, 503, 504) or (
                cost is not None and float(cost) > (0.007 if arm == "exa" else 1)
            ):
                raise SystemExit("Unexpected rate, limit or request error. No retry.")
        tavily_remaining(http, keys["tavily"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirmed-free-only", action="store_true",
                        help="Only after approval for 72 free Tavily credits and 36 Starter Auto searches.")
    parser.add_argument("--through", type=int, choices=range(1, 37), default=36)
    args = parser.parse_args()
    if not args.confirmed_free_only:
        print("Offline preview only:", len(list(plan())), "planned calls. No keys read.")
        raise SystemExit
    local = dotenv_values(".env", interpolate=False)
    keys = {name: (local.get(k) or os.environ.get(k) or "").strip()
            for name, k in (("tavily", "TAVILY_API_KEY"), ("exa", "EXA_API_KEY"))}
    if not all(keys.values()):
        raise SystemExit("Missing Tavily or Exa key.")
    os.umask(0o077)
    PRIVATE.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False,
                      limits=httpx.Limits(max_keepalive_connections=0)) as client:
        run(client, keys, args.through, PRIVATE)
