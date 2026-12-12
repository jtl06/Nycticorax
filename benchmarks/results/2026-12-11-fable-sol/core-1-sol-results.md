# Benchmark Results

Revision: `c6a8294 + working tree`
Captured: `2026-12-12T03:21:21.784636+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `05f1d571e9624576a6e1a5a509c398f9`
- Manifest version: `32`
- Mode: `fixtures`
- Started: `2026-12-12T03:21:14.557239+00:00`
- Runtime: `7.2s`
- Pass rate: `3/3` (100.0%)
- Check score: `36/36` (100.0%)
- End-to-end latency: avg `2409ms`, p50 `2337ms`, p90 `3090ms`, max `3090ms`
- Agent averages: reply `2408ms`, turns `1`, tools `0.33`, tokens `3972`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-suggested-comeback` | 1 | PASS | 9/9 | gpt-6.1-sol | openai | - | 1 | 3,689 | final_text | - | 3.1s |
| `fixture-actual-quote` | 1 | PASS | 9/9 | gpt-6.1-sol | openai | - | 1 | 3,689 | final_text | - | 2.3s |
| `fixture-active-watchlist` | 1 | PASS | 18/18 | gpt-6.1-sol | openai | market_report | 1 | 4,538 | final_text | - | 1.8s |
