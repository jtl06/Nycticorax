# Benchmark Results

[December 19 Fable Standard scope checks and retests](../2026-12-19-fable-scope/results.md) |
[Raw traces](traces.md) | [Chart](chart-b6666c3784045740.png)

Five targeted turns, not the full suite. The earlier
[YTD check](../2026-12-19-fable-ytd/results.md) is archived separately.

Revision: `1f9ac5d + working tree`
Captured: `2026-12-19T21:41:25.391961+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `ed1feba3020f4f828fb4685c042370b5`
- Manifest version: `5`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-19T21:41:07.487945+00:00`
- Runtime: `17.9s`
- Pass rate: `5/5` (100.0%)
- Check score: `46/46` (100.0%)
- End-to-end latency: avg `2520ms`, p50 `1684ms`, p90 `6224ms`, max `6224ms`
- Agent averages: reply `2486ms`, turns `1.4`, tools `0.6`, tokens `10933`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-pay-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,839 | final_text | - | 1.0s |
| `mock-pay-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,972 | final_text | - | 1.3s |
| `mock-rank-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | market_report | 1 | 7,159 | final_text | - | 1.7s |
| `mock-rank-2` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | url_extract, web | 3 | 25,741 | final_text | - | 6.2s |
| `mock-rank-3` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,953 | final_text | - | 2.4s |
