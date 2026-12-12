# Benchmark Results

Revision: `c6a8294 + working tree`
Captured: `2026-12-12T03:20:43.938223+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `c92248f1471d4c4b87e65a440138e2ee`
- Manifest version: `32`
- Mode: `fixtures`
- Started: `2026-12-12T03:20:40.864984+00:00`
- Runtime: `3.1s`
- Pass rate: `3/3` (100.0%)
- Check score: `36/36` (100.0%)
- End-to-end latency: avg `1025ms`, p50 `1067ms`, p90 `1159ms`, max `1159ms`
- Agent averages: reply `1023ms`, turns `1`, tools `0.33`, tokens `7949`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-suggested-comeback` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,489 | final_text | - | 1.2s |
| `fixture-actual-quote` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,507 | final_text | - | 0.8s |
| `fixture-active-watchlist` | 1 | PASS | 18/18 | claude-fable-5-2 | anthropic | market_report | 1 | 8,852 | final_text | - | 1.1s |
