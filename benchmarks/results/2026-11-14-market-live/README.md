# Live Market Regression Run

Run date: November 14, 2026 (America/Los_Angeles).
Base revision: b74bd84. Candidate: only the nullable view/period default fix in
stock_workflows.py, plus its regression and a decimal-aware benchmark privacy test.

## Results

- Before: 15 completed attempts, 1 pass / 14 failures. Stopped the batch after
  observing repeated invalid market_report arguments. One cancelled API request
  retains its full conservative reservation in spend.json.
- After: 39 attempts across 13 fixture cases, each repeated three times:
  33 pass / 6 fail, 513/534 checks. Average 2,588 ms; median 2,074 ms;
  p90 4,823 ms. These are local agent-loop timings, not Discord delivery timings.
- Both actual-conversation scenarios passed every turn: 24/24 attempts.
  The new report-receipt scenario passed 9/9; the five-turn bad-bot basket
  scenario passed 15/15. Prior actual answers and numeric receipts are carried
  into the next turn. Session changes preserve the basket, a subset narrows it,
  and the unrelated turn does not inherit the market task.
- Live providers: SpaceX passed (11.7 seconds). SPY returned a usable typed
  report in 2.9 seconds but failed the old quote-only successful-tool check.
- The semis canary did not complete: the experiment's conservative request-shape
  guard rejected a later model request before sending it. Do not count it as
  a pass or as a provider outage. Completed earlier model/search calls remain
  in the spend ledger; no final semis execution/trace was returned.

## Confirmed Defect

Responses strict schemas send unused optional fields as null. The live call was:

```json
{"symbols":["NVDA","AMD"],"session":"latest","view":"quotes","period":null,"display":"image","finish":true}
```

The parser rejected period=null. The candidate treats null view/period as
their documented defaults, while continuing to reject unsupported values.
Before failures and after results are preserved, not rescored away.

## Remaining Evaluation Issues

1. fixture-active-watchlist failed three times solely because the evaluator
   required successful quote instead of accepting successful market_report.
   All seven requested symbols were present with typed provider values.
   The same evaluator inconsistency affected the live SPY canary.
2. fixture-overnight-watchlist failed three times: its old prose memory names
   symbols, but it supplies no canonical typed watchlist to the isolated
   market-report provider. The model calls the default list and receives
   an empty-watchlist response. This fixture/runtime mismatch needs a separate fix;
   the run does not establish that production stored watchlists are empty.

## Configuration And Scope

- Live GPT-6.1 Terra, high effort, Responses, standard service tier.
- Temporary isolated SQLite; no Railway production writes or Discord posts.
- Controlled fixture evidence for the repeated suite; configured real quote,
  extraction and search providers for the live canaries.
- Cross-provider fallback and quick/deep alternate models disabled for a
  conservatively price-bounded primary-model test, not an availability test.
- SDK automatic retries disabled. Raw transcripts are unabridged runner dumps
  for completed attempts, including successes, failures, calls and tool evidence.
- Before/canary interrupted summaries were reconstructed from unchanged completed
  execution records and re-evaluated offline. Their reported start time is the
  reconstruction time and runtime is the sum of completed attempt latencies;
  use the after batch for wall-time totals. No missing execution was invented.

## Spend

Conservative accounted ceiling: $1.33864 out of the authorized $2.
This is not an invoice: it ignores cache/data-sharing discounts, prices all input
at $2.50/M (the short-context 12h-write upper rate), includes output at $5/M,
retains the cancelled request's maximum reservation and charges two Tavily
credits per search/extract even when actual usage is lower.

Pricing checked November 14:
[OpenAI](https://developers.openai.com/api/docs/pricing),
[Tavily](https://docs.tavily.com/documentation/api-credits).
The guard rejects unknown models, nonstandard tiers, hosted tools, invisible
previous-response input, images, output caps above 8,192 and serialized input
bounds above 100,000 bytes. Each request is reserved before being sent.

## Artifacts

- [Before results](before-results.md) / [raw traces](before-traces.md)
- [After results](after-results.md) / [raw traces](after-traces.md)
- [Completed canary results](canary-completed-results.md) /
  [raw traces](canary-completed-traces.md)
- [Machine-readable after baseline](after-baseline.json)
- [Spend ledger](spend.json)
- executions.jsonl, after-executions.jsonl and canary-executions.jsonl retain the
  original completed execution records, without paraphrasing.

Candidate code is local only: not committed, pushed or deployed in this task.
Validation: scripts/check_ci.py passed lint, targeted type checks, compilation
and all 1,180 offline tests. The exact live null payload is covered.
