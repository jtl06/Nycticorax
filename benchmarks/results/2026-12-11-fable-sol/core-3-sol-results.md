# Benchmark Results

Revision: `c6a8294 + working tree`
Captured: `2026-12-12T03:21:40.285036+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `c1e6091a8b3b4330ace50901198d0acf`
- Manifest version: `32`
- Mode: `fixtures`
- Started: `2026-12-12T03:21:34.436647+00:00`
- Runtime: `5.8s`
- Pass rate: `3/3` (100.0%)
- Check score: `36/36` (100.0%)
- End-to-end latency: avg `1949ms`, p50 `2001ms`, p90 `2084ms`, max `2084ms`
- Agent averages: reply `1949ms`, turns `1`, tools `0.33`, tokens `3972`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-suggested-comeback` | 1 | PASS | 9/9 | gpt-6.1-sol | openai | - | 1 | 3,685 | final_text | - | 2.0s |
| `fixture-actual-quote` | 1 | PASS | 9/9 | gpt-6.1-sol | openai | - | 1 | 3,693 | final_text | - | 1.8s |
| `fixture-active-watchlist` | 1 | PASS | 18/18 | gpt-6.1-sol | openai | market_report | 1 | 4,538 | final_text | - | 2.1s |
