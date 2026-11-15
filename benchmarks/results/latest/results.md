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

- [Before results](../2026-11-14-market-live/before-results.md) / [raw traces](../2026-11-14-market-live/before-traces.md)
- [After results](../2026-11-14-market-live/after-results.md) / [raw traces](../2026-11-14-market-live/after-traces.md)
- [Completed canary results](../2026-11-14-market-live/canary-completed-results.md) /
  [raw traces](../2026-11-14-market-live/canary-completed-traces.md)
- [Machine-readable after baseline](../2026-11-14-market-live/after-baseline.json)
- [Spend ledger](../2026-11-14-market-live/spend.json)
- executions.jsonl, after-executions.jsonl and canary-executions.jsonl retain the
  original completed execution records, without paraphrasing.

Candidate code is local only: not committed, pushed or deployed in this task.
Validation: scripts/check_ci.py passed lint, targeted type checks, compilation
and all 1,180 offline tests. The exact live null payload is covered.


# Benchmark Results

Revision: `b74bd84 + working tree`
Captured: `2026-11-15T00:21:43.486845+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `df5c1fefcf6f484090f492b88b34c5e0`
- Manifest version: `30`
- Mode: `fixtures`
- Started: `2026-11-15T00:20:02.558927+00:00`
- Runtime: `100.9s`
- Pass rate: `33/39` (84.6%)
- Check score: `513/534` (96.1%)
- End-to-end latency: avg `2588ms`, p50 `2074ms`, p90 `4823ms`, max `5747ms`
- Agent averages: reply `2584ms`, turns `1.15`, tools `0.92`, tokens `5072`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-report-receipt-1` | 1 | PASS | 15/15 | gpt-6.1-terra | openai | market_report | 1 | 4,395 | final_text | - | 2.5s |
| `fixture-report-receipt-1` | 2 | PASS | 15/15 | gpt-6.1-terra | openai | market_report | 1 | 4,412 | final_text | - | 1.8s |
| `fixture-report-receipt-1` | 3 | PASS | 15/15 | gpt-6.1-terra | openai | market_report | 1 | 4,395 | final_text | - | 1.5s |
| `fixture-report-receipt-2` | 1 | PASS | 16/16 | gpt-6.1-terra | openai | market_report | 1 | 4,937 | final_text | - | 2.1s |
| `fixture-report-receipt-2` | 2 | PASS | 16/16 | gpt-6.1-terra | openai | market_report | 1 | 4,946 | final_text | - | 1.8s |
| `fixture-report-receipt-2` | 3 | PASS | 16/16 | gpt-6.1-terra | openai | market_report | 1 | 4,956 | final_text | - | 1.9s |
| `fixture-report-receipt-3` | 1 | PASS | 14/14 | gpt-6.1-terra | openai | market_report | 1 | 4,935 | final_text | - | 1.9s |
| `fixture-report-receipt-3` | 2 | PASS | 14/14 | gpt-6.1-terra | openai | market_report | 1 | 4,932 | final_text | - | 1.8s |
| `fixture-report-receipt-3` | 3 | PASS | 14/14 | gpt-6.1-terra | openai | market_report | 1 | 4,926 | final_text | - | 1.9s |
| `fixture-market-overnight-session` | 1 | PASS | 12/12 | gpt-6.1-terra | openai | market_report | 1 | 3,531 | final_text | - | 1.6s |
| `fixture-market-overnight-session` | 2 | PASS | 12/12 | gpt-6.1-terra | openai | market_report | 1 | 3,526 | final_text | - | 1.5s |
| `fixture-market-overnight-session` | 3 | PASS | 12/12 | gpt-6.1-terra | openai | market_report | 1 | 3,534 | final_text | - | 1.7s |
| `fixture-market-casual-ah-boundary` | 1 | PASS | 11/11 | gpt-6.1-terra | openai | quote | 2 | 7,618 | final_text | - | 5.7s |
| `fixture-market-casual-ah-boundary` | 2 | PASS | 11/11 | gpt-6.1-terra | openai | quote | 2 | 7,569 | final_text | - | 4.2s |
| `fixture-market-casual-ah-boundary` | 3 | PASS | 11/11 | gpt-6.1-terra | openai | quote | 2 | 7,648 | final_text | - | 5.1s |
| `fixture-market-explicit-close` | 1 | PASS | 12/12 | gpt-6.1-terra | openai | price_hist, quote | 2 | 7,585 | final_text | - | 5.1s |
| `fixture-market-explicit-close` | 2 | PASS | 12/12 | gpt-6.1-terra | openai | price_hist, quote | 2 | 7,543 | final_text | - | 4.8s |
| `fixture-market-explicit-close` | 3 | PASS | 12/12 | gpt-6.1-terra | openai | price_hist, quote | 2 | 7,582 | final_text | - | 4.7s |
| `fixture-active-watchlist` | 1 | FAIL | 17/18 | gpt-6.1-terra | openai | market_report | 1 | 4,511 | final_text | - | 2.1s |
| `fixture-active-watchlist` | 2 | FAIL | 17/18 | gpt-6.1-terra | openai | market_report | 1 | 4,505 | final_text | - | 2.0s |
| `fixture-active-watchlist` | 3 | FAIL | 17/18 | gpt-6.1-terra | openai | market_report | 1 | 4,484 | final_text | - | 1.8s |
| `fixture-overnight-watchlist` | 1 | FAIL | 12/18 | gpt-6.1-terra | openai | market_report | 1 | 3,792 | final_text | - | 1.9s |
| `fixture-overnight-watchlist` | 2 | FAIL | 12/18 | gpt-6.1-terra | openai | market_report | 1 | 3,782 | final_text | - | 1.7s |
| `fixture-overnight-watchlist` | 3 | FAIL | 12/18 | gpt-6.1-terra | openai | market_report | 1 | 3,862 | final_text | - | 2.9s |
| `fixture-badbot-basket-1` | 1 | PASS | 11/11 | gpt-6.1-terra | openai | - | 1 | 4,515 | final_text | - | 3.1s |
| `fixture-badbot-basket-1` | 2 | PASS | 11/11 | gpt-6.1-terra | openai | - | 1 | 4,495 | final_text | - | 2.8s |
| `fixture-badbot-basket-1` | 3 | PASS | 11/11 | gpt-6.1-terra | openai | - | 1 | 4,522 | final_text | - | 2.8s |
| `fixture-badbot-basket-2` | 1 | PASS | 14/14 | gpt-6.1-terra | openai | market_report | 1 | 4,502 | final_text | - | 2.1s |
| `fixture-badbot-basket-2` | 2 | PASS | 14/14 | gpt-6.1-terra | openai | market_report | 1 | 4,518 | final_text | - | 2.4s |
| `fixture-badbot-basket-2` | 3 | PASS | 14/14 | gpt-6.1-terra | openai | market_report | 1 | 4,502 | final_text | - | 1.8s |
| `fixture-badbot-basket-3` | 1 | PASS | 15/15 | gpt-6.1-terra | openai | market_report | 1 | 5,124 | final_text | - | 2.9s |
| `fixture-badbot-basket-3` | 2 | PASS | 15/15 | gpt-6.1-terra | openai | market_report | 1 | 5,117 | final_text | - | 1.8s |
| `fixture-badbot-basket-3` | 3 | PASS | 15/15 | gpt-6.1-terra | openai | market_report | 1 | 5,133 | final_text | - | 2.1s |
| `fixture-badbot-basket-4` | 1 | PASS | 13/13 | gpt-6.1-terra | openai | market_report | 1 | 5,121 | final_text | - | 1.9s |
| `fixture-badbot-basket-4` | 2 | PASS | 13/13 | gpt-6.1-terra | openai | market_report | 1 | 5,130 | final_text | - | 1.6s |
| `fixture-badbot-basket-4` | 3 | PASS | 13/13 | gpt-6.1-terra | openai | market_report | 1 | 5,126 | final_text | - | 2.7s |
| `fixture-badbot-basket-5` | 1 | PASS | 9/9 | gpt-6.1-terra | openai | - | 1 | 5,377 | final_text | - | 4.0s |
| `fixture-badbot-basket-5` | 2 | PASS | 9/9 | gpt-6.1-terra | openai | - | 1 | 5,305 | final_text | - | 2.1s |
| `fixture-badbot-basket-5` | 3 | PASS | 9/9 | gpt-6.1-terra | openai | - | 1 | 5,407 | final_text | - | 3.0s |

## Failures and errors

- `fixture-active-watchlist` attempt 1: tool:succeeded:quote: quote did not succeed
- `fixture-active-watchlist` attempt 2: tool:succeeded:quote: quote did not succeed
- `fixture-active-watchlist` attempt 3: tool:succeeded:quote: quote did not succeed
- `fixture-overnight-watchlist` attempt 1: answer:matches:1: required pattern '\\bNVDA\\b' was missing; answer:matches:2: required pattern '\\b(?:SPY|QQQ|SOXX)\\b' was missing; answer:matches:3: required pattern '\\bovernight\\b' was missing; tool:succeeded:quote: quote did not succeed; metric:min:stock_quote_success_symbol_count: observed None; required at least 6; grounding:valid: no successful grounded-answer metric was recorded
- `fixture-overnight-watchlist` attempt 2: answer:matches:1: required pattern '\\bNVDA\\b' was missing; answer:matches:2: required pattern '\\b(?:SPY|QQQ|SOXX)\\b' was missing; answer:matches:3: required pattern '\\bovernight\\b' was missing; tool:succeeded:quote: quote did not succeed; metric:min:stock_quote_success_symbol_count: observed None; required at least 6; grounding:valid: no successful grounded-answer metric was recorded
- `fixture-overnight-watchlist` attempt 3: answer:matches:1: required pattern '\\bNVDA\\b' was missing; answer:matches:2: required pattern '\\b(?:SPY|QQQ|SOXX)\\b' was missing; answer:matches:3: required pattern '\\bovernight\\b' was missing; tool:succeeded:quote: quote did not succeed; metric:min:stock_quote_success_symbol_count: observed None; required at least 6; grounding:valid: no successful grounded-answer metric was recorded


# Benchmark Results

Revision: `b74bd84 + working tree`
Captured: `2026-11-15T00:24:06.014093+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `canary-completed-interrupted`
- Manifest version: `30`
- Mode: `canaries`
- Started: `2026-11-15T00:24:05.457156+00:00`
- Runtime: `14.5s`
- Pass rate: `1/2` (50.0%)
- Check score: `31/32` (96.9%)
- End-to-end latency: avg `7274ms`, p50 `2853ms`, p90 `11695ms`, max `11695ms`
- Agent averages: reply `7274ms`, turns `2.5`, tools `2`, tokens `10660`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `canary-spy-quote` | 1 | FAIL | 14/15 | gpt-6.1-terra | openai | market_report | 1 | 3,351 | final_text | - | 2.9s |
| `canary-spacex-price` | 1 | PASS | 17/17 | gpt-6.1-terra | openai | quote, url_extract, web | 4 | 17,970 | final_text | - | 11.7s |

## Failures and errors

- `canary-spy-quote` attempt 1: tool:succeeded:quote: quote did not succeed
