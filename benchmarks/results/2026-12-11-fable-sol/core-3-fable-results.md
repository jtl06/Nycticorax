# Benchmark Results

Revision: `c6a8294 + working tree`
Captured: `2026-12-12T03:21:34.319916+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `692fdd9f995b41d3aa4b23459687f698`
- Manifest version: `32`
- Mode: `fixtures`
- Started: `2026-12-12T03:21:31.724152+00:00`
- Runtime: `2.6s`
- Pass rate: `3/3` (100.0%)
- Check score: `36/36` (100.0%)
- End-to-end latency: avg `865ms`, p50 `856ms`, p90 `896ms`, max `896ms`
- Agent averages: reply `864ms`, turns `1`, tools `0.33`, tokens `7946`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-suggested-comeback` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,488 | final_text | - | 0.8s |
| `fixture-actual-quote` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,497 | final_text | - | 0.9s |
| `fixture-active-watchlist` | 1 | PASS | 18/18 | claude-fable-5-2 | anthropic | market_report | 1 | 8,852 | final_text | - | 0.9s |
