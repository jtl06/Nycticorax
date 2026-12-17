# Benchmark Results

Revision: `9a701f9 + working tree`
Captured: `2026-12-17T03:12:35.363362+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `e3a525edd0aa4a4aa4c5c4728d53c4fc`
- Manifest version: `36`
- Mode: `fixtures`
- Started: `2026-12-17T03:12:31.619104+00:00`
- Runtime: `3.7s`
- Pass rate: `3/3` (100.0%)
- Check score: `36/36` (100.0%)
- End-to-end latency: avg `1232ms`, p50 `1177ms`, p90 `1371ms`, max `1371ms`
- Agent averages: reply `1232ms`, turns `1`, tools `0`, tokens `6492`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-style-depth` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,486 | final_text | - | 1.4s |
| `fixture-style-depth` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,487 | final_text | - | 1.2s |
| `fixture-style-depth` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,502 | final_text | - | 1.1s |
