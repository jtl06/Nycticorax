# Benchmark Results

Revision: `c6a8294 + working tree`
Captured: `2026-12-12T03:21:28.777855+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `ba58c032c4754fa4b2e2568f1326a865`
- Manifest version: `32`
- Mode: `fixtures`
- Started: `2026-12-12T03:21:21.922356+00:00`
- Runtime: `6.9s`
- Pass rate: `3/3` (100.0%)
- Check score: `36/36` (100.0%)
- End-to-end latency: avg `2285ms`, p50 `2507ms`, p90 `2663ms`, max `2663ms`
- Agent averages: reply `2284ms`, turns `1`, tools `0.33`, tokens `3970`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-suggested-comeback` | 1 | PASS | 9/9 | gpt-6.1-sol | openai | - | 1 | 3,681 | final_text | - | 1.7s |
| `fixture-actual-quote` | 1 | PASS | 9/9 | gpt-6.1-sol | openai | - | 1 | 3,692 | final_text | - | 2.7s |
| `fixture-active-watchlist` | 1 | PASS | 18/18 | gpt-6.1-sol | openai | market_report | 1 | 4,538 | final_text | - | 2.5s |
