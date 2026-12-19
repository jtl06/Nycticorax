# Benchmark Results

Revision: `1f9ac5d + working tree`
Captured: `2026-12-19T21:39:14.678265+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `b79b992da4cd4a2886d0e083e766066d`
- Manifest version: `5`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-19T21:38:55.827732+00:00`
- Runtime: `18.8s`
- Pass rate: `5/5` (100.0%)
- Check score: `46/46` (100.0%)
- End-to-end latency: avg `3074ms`, p50 `2062ms`, p90 `7903ms`, max `7903ms`
- Agent averages: reply `3037ms`, turns `1.4`, tools `1`, tokens `11535`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-pay-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,873 | final_text | - | 1.7s |
| `mock-pay-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,004 | final_text | - | 1.3s |
| `mock-rank-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | market_report | 1 | 7,154 | final_text | - | 2.1s |
| `mock-rank-2` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 28,686 | final_text | - | 7.9s |
| `mock-rank-3` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,956 | final_text | - | 2.3s |
