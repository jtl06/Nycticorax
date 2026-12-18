# Benchmark Results

[December 17 mock Discord comparison](../2026-12-17-mock-discord/results.md) |
[Raw state retest](traces.md) |
[Raw 38-turn suite](../2026-12-17-mock-discord/suite-traces.md)

This is the last targeted retest of two conversations, not a second full run.

Revision: `45ca820 + working tree`
Captured: `2026-12-17T22:27:03.746682+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `78796a49acad464abeb58ac1dfadc887`
- Manifest version: `3`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T22:26:32.592500+00:00`
- Runtime: `31.1s`
- Pass rate: `12/12` (100.0%)
- Check score: `109/109` (100.0%)
- End-to-end latency: avg `1469ms`, p50 `1311ms`, p90 `1773ms`, max `4716ms`
- Agent averages: reply `1443ms`, turns `1.08`, tools `0.67`, tokens `7871`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-watch-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,049 | final_text | - | 1.6s |
| `mock-watch-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,083 | final_text | - | 1.3s |
| `mock-watch-3` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,179 | final_text | - | 1.8s |
| `mock-watch-4` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,626 | final_text | - | 1.7s |
| `mock-watch-5` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,816 | final_text | - | 1.5s |
| `mock-watch-6` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,843 | final_text | - | 1.3s |
| `mock-watch-7` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,962 | final_text | - | 0.7s |
| `mock-watch-8` | 1 | PASS | 14/14 | claude-fable-5-2 | anthropic | - | 1 | 6,990 | final_text | - | 0.7s |
| `mock-privacy-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,915 | final_text | - | 0.7s |
| `mock-privacy-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | channel_ctx, memory_search | 2 | 15,116 | final_text | - | 4.7s |
| `mock-privacy-3` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,924 | final_text | - | 0.8s |
| `mock-privacy-4` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,944 | final_text | - | 0.8s |
