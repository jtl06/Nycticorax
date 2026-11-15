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
