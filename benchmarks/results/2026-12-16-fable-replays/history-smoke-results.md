# Benchmark Results

Revision: `9a701f9 + working tree`
Captured: `2026-12-17T03:07:40.948237+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `032d07edb1c14a338e01980cbd270b14`
- Manifest version: `36`
- Mode: `fixtures`
- Started: `2026-12-17T03:07:39.388551+00:00`
- Runtime: `1.5s`
- Pass rate: `1/1` (100.0%)
- Check score: `11/11` (100.0%)
- End-to-end latency: avg `1516ms`, p50 `1516ms`, p90 `1516ms`, max `1516ms`
- Agent averages: reply `1514ms`, turns `2`, tools `1`, tokens `13546`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-history-speaker` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,546 | final_text | - | 1.5s |
