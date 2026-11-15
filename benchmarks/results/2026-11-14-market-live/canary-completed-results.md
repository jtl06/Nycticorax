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
