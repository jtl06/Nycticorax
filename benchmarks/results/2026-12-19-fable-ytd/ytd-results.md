# Benchmark Results

Revision: `4f3227b + working tree`
Captured: `2026-12-19T05:32:04.754073+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `fa50367558b54c9788d5ab0cdf381457`
- Manifest version: `4`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-19T05:31:57.647097+00:00`
- Runtime: `7.1s`
- Pass rate: `3/3` (100.0%)
- Check score: `36/36` (100.0%)
- End-to-end latency: avg `1838ms`, p50 `1838ms`, p90 `1879ms`, max `1879ms`
- Agent averages: reply `1635ms`, turns `1`, tools `1`, tokens `7212`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-ytd-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 7,212 | final_text | - | 1.9s |
| `mock-ytd-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 7,212 | final_text | - | 1.8s |
| `mock-ytd-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 7,212 | final_text | - | 1.8s |
