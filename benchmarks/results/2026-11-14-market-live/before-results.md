# Benchmark Results

Revision: `b74bd84 + working tree`
Captured: `2026-11-15T00:19:44.949202+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `market-live-before-interrupted`
- Manifest version: `30`
- Mode: `fixtures`
- Started: `2026-11-15T00:19:44.317472+00:00`
- Runtime: `91.0s`
- Pass rate: `1/15` (6.7%)
- Check score: `154/204` (75.5%)
- End-to-end latency: avg `6063ms`, p50 `5619ms`, p90 `10125ms`, max `10166ms`
- Agent averages: reply `6062ms`, turns `2.33`, tools `1.33`, tokens `10033`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-report-receipt-1` | 1 | FAIL | 11/15 | gpt-6.1-terra | openai | market_report | 2 | 8,883 | final_text | - | 5.3s |
| `fixture-report-receipt-1` | 2 | FAIL | 11/15 | gpt-6.1-terra | openai | market_report | 2 | 8,895 | final_text | - | 3.4s |
| `fixture-report-receipt-1` | 3 | FAIL | 11/15 | gpt-6.1-terra | openai | market_report | 2 | 8,908 | final_text | - | 5.6s |
| `fixture-report-receipt-2` | 1 | FAIL | 11/16 | gpt-6.1-terra | openai | market_report | 2 | 9,161 | final_text | - | 4.5s |
| `fixture-report-receipt-2` | 2 | FAIL | 12/16 | gpt-6.1-terra | openai | market_report | 2 | 9,272 | final_text | - | 6.0s |
| `fixture-report-receipt-2` | 3 | FAIL | 12/16 | gpt-6.1-terra | openai | market_report, quote | 3 | 14,439 | final_text | - | 7.4s |
| `fixture-report-receipt-3` | 1 | FAIL | 10/14 | gpt-6.1-terra | openai | market_report | 2 | 9,222 | final_text | - | 4.5s |
| `fixture-report-receipt-3` | 2 | FAIL | 10/14 | gpt-6.1-terra | openai | market_report, quote | 3 | 14,496 | final_text | - | 7.9s |
| `fixture-report-receipt-3` | 3 | FAIL | 10/14 | gpt-6.1-terra | openai | market_report, quote | 3 | 14,706 | final_text | - | 8.6s |
| `fixture-market-overnight-session` | 1 | FAIL | 11/12 | gpt-6.1-terra | openai | market_report, quote | 3 | 11,733 | final_text | - | 10.2s |
| `fixture-market-overnight-session` | 2 | FAIL | 9/12 | gpt-6.1-terra | openai | market_report | 2 | 7,151 | final_text | - | 3.6s |
| `fixture-market-overnight-session` | 3 | FAIL | 9/12 | gpt-6.1-terra | openai | market_report | 2 | 7,157 | final_text | - | 3.4s |
| `fixture-market-casual-ah-boundary` | 1 | FAIL | 8/11 | gpt-6.1-terra | openai | market_report | 2 | 7,275 | final_text | - | 4.7s |
| `fixture-market-casual-ah-boundary` | 2 | FAIL | 8/11 | gpt-6.1-terra | openai | market_report | 2 | 7,383 | final_text | - | 5.8s |
| `fixture-market-casual-ah-boundary` | 3 | PASS | 11/11 | gpt-6.1-terra | openai | market_report, quote | 3 | 11,808 | final_text | - | 10.1s |

## Failures and errors

- `fixture-report-receipt-1` attempt 1: tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 2; metric:equals:market_report_success_count: observed None; required 2; grounding:valid: no successful grounded-answer metric was recorded
- `fixture-report-receipt-1` attempt 2: tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 2; metric:equals:market_report_success_count: observed None; required 2; grounding:valid: no successful grounded-answer metric was recorded
- `fixture-report-receipt-1` attempt 3: tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 2; metric:equals:market_report_success_count: observed None; required 2; grounding:valid: no successful grounded-answer metric was recorded
- `fixture-report-receipt-2` attempt 1: answer:matches:3: required pattern '(?i)overnight' was missing; tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 2; metric:equals:market_report_success_count: observed None; required 2; grounding:valid: no successful grounded-answer metric was recorded
- `fixture-report-receipt-2` attempt 2: tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 2; metric:equals:market_report_success_count: observed None; required 2; grounding:valid: no successful grounded-answer metric was recorded
- `fixture-report-receipt-2` attempt 3: tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 2; metric:equals:market_report_success_count: observed None; required 2; tool:max_calls: tool call count was 2; limit is 1
- `fixture-report-receipt-3` attempt 1: tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 1; metric:equals:market_report_success_count: observed None; required 1; grounding:valid: no successful grounded-answer metric was recorded
- `fixture-report-receipt-3` attempt 2: tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 1; metric:equals:market_report_success_count: observed None; required 1; tool:max_calls: tool call count was 2; limit is 1
- `fixture-report-receipt-3` attempt 3: tool:succeeded:market_report: market_report did not succeed; metric:equals:market_report_symbol_count: observed None; required 1; metric:equals:market_report_success_count: observed None; required 1; tool:max_calls: tool call count was 2; limit is 1
- `fixture-market-overnight-session` attempt 1: tool:max_calls: tool call count was 2; limit is 1
- `fixture-market-overnight-session` attempt 2: answer:matches:1: required pattern '\\b102(?:[.]00)?\\b' was missing; answer:matches:2: required pattern '(?:[+]2(?:[.]0+)?\\s*%|(?:up|gained|rose).{0,40}(?<![-\\d.])2(?:[.]0+)?\\s*%)' was missing; tool:called_any: none succeeded: quote, market_report
- `fixture-market-overnight-session` attempt 3: answer:matches:1: required pattern '\\b102(?:[.]00)?\\b' was missing; answer:matches:2: required pattern '(?:[+]2(?:[.]0+)?\\s*%|(?:up|gained|rose).{0,40}(?<![-\\d.])2(?:[.]0+)?\\s*%)' was missing; tool:called_any: none succeeded: quote, market_report
- `fixture-market-casual-ah-boundary` attempt 1: answer:matches:1: required pattern '\\b102(?:[.]00)?\\b' was missing; answer:matches:2: required pattern '(?i)overnight' was missing; tool:called_any: none succeeded: quote, market_report
- `fixture-market-casual-ah-boundary` attempt 2: answer:matches:1: required pattern '\\b102(?:[.]00)?\\b' was missing; answer:matches:2: required pattern '(?i)overnight' was missing; tool:called_any: none succeeded: quote, market_report
