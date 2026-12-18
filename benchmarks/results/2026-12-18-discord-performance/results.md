# Discord replay and latency checks | December 18, 2026

**No changed answers, tool checks or grades across 50 saved turns.** The baseline
passed 30/30 timed checks and the candidate passed 33/33, including three private
watchlist clicks. No measured case regressed. This is controlled offline testing,
not a prediction of live Discord latency. Additional API cost: **$0**.

## Paired timing checks

Median milliseconds over three matching delay profiles. The same simulator ran
against the exported Nycti runtime at `ad700a6` and the candidate at `d8ac78f`.
Each chat probe measures orchestration through the answer, not Discord network
delivery. The button measures the dispatch through receipt, not PNG rendering or
upload. [Baseline events](baseline.json) and [candidate events](candidate.json)
include the injected delays, timing, cancellation, model turns and outputs.

| Scenario | Before | After | Result |
| --- | ---: | ---: | --- |
| Fresh, complete Yahoo price first | 3,096 | 1,749 | Same price and comparison; no waiting for secondary |
| Primary first | 3,096 | 3,094 | Still waits for the session-aware price |
| Stale Yahoo price | 3,096 | 3,095 | Newer primary date wins |
| Yahoo outage | 3,096 | 3,095 | Primary still supplies the price |
| Partially overlapping web batches | 8,319 | 8,321 | Four provider reads become three; remaining reads run in parallel |
| Successive searches returning identical evidence | 15,453 | 8,321 | Five model turns become three, four searches become two |
| Short older conversation | 17,362 | 2,359 | Keeps the meeting location without a summary request |
| Long older conversation | 17,367 | 5,360 | Preserves a recent detail when the summary stalls |
| Slow but successful provider recovery | 11,568 | 11,568 | Still returns the recovered answer |
| Unresponsive provider recovery | 45,002 | 15,555 | Same fallback delivered sooner, **not** a successful answer |
| My Stocks | n/a | 563 | Clicker's list, not the displayed basket; zero model calls |

The three delay profiles use recent aggregate tool and model step durations as
inputs (low / typical / high): model 858 / 1,172 / 2,960 ms, web 2,109 / 2,391 /
3,431 ms, quote 319 / 559 / 1,863 ms and market report 1,742 / 1,906 / 2,269 ms.
The feed split is hypothetical: telemetry records complete tools, not individual
vendors. Repeated evidence and stalled recovery are stress cases. The history
fixture deliberately stalls a summary for 15,009 ms. A real HTTP thread can still
finish after a canceled wait; a separate unit test checks late 429 handling.

## Quality and interpretation

Both runs replay the [December 17 Standard-speed decisions](../2026-12-17-mock-discord/results.md)
through actual tool handlers, synthetic Discord and temporary SQLite. Both score
36/38 on the original suite and 12/12 on the targeted state retests. The original
traces still contain a price request for a list-only question and an unnecessary
mention of the requester's own preference. The retest is separate, not a new
38/38 run. Tool fixtures match after normalizing ticker order; the replay uses
the final answer in place of an unrecorded intermediate draft. This detects
harness regressions, not changes to live model judgment.

The preliminary [before](before.json) and [after](after.json) runs cover eight
of the same scenarios. Use the expanded pair above for comparisons. From the
repository root, with the project installed:

```sh
dir=benchmarks/results/2026-12-18-discord-performance
python scripts/simulate_discord.py --compare "$dir/baseline.json" "$dir/candidate.json"
```

The comparison requires matching samples, checks answers and model call counts
and flags median increases exceeding both 15% and 250 ms. For a new run use
[`--timed 3` and a new output path](../../README.md#mock-performance-offline).
