# Benchmark Results

[December 18 Fable Standard comparison](../2026-12-18-fable-discord/results.md) |
[Full raw traces](traces.md)

Revision: `2e5b74d`
Captured: `2026-12-18T02:52:47.651407+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `f82a9217a9304b139efc551c42c75c01`
- Manifest version: `3`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-18T02:50:27.848235+00:00`
- Runtime: `139.7s`
- Pass rate: `38/38` (100.0%)
- Check score: `326/326` (100.0%)
- End-to-end latency: avg `2519ms`, p50 `1354ms`, p90 `5602ms`, max `8283ms`
- Agent averages: reply `2496ms`, turns `1.5`, tools `0.82`, tokens `11045`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-earnings-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,107 | final_text | - | 4.4s |
| `mock-earnings-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 24,927 | final_text | - | 8.3s |
| `mock-earnings-3` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,181 | final_text | - | 1.0s |
| `mock-earnings-4` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 7,235 | final_text | - | 1.2s |
| `mock-withheld-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | web | 2 | 14,433 | final_text | - | 3.3s |
| `mock-withheld-2` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | channel_ctx, web | 2 | 15,643 | final_text | - | 4.8s |
| `mock-broken-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | url_extract, web | 3 | 22,268 | final_text | - | 5.2s |
| `mock-transfer-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | channel_ctx, url_extract, web | 3 | 23,180 | final_text | - | 6.2s |
| `mock-transfer-2` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 6,902 | final_text | - | 1.2s |
| `mock-watch-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,049 | final_text | - | 1.3s |
| `mock-watch-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,083 | final_text | - | 1.3s |
| `mock-watch-3` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,179 | final_text | - | 2.0s |
| `mock-watch-4` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,625 | final_text | - | 2.2s |
| `mock-watch-5` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,815 | final_text | - | 1.3s |
| `mock-watch-6` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,842 | final_text | - | 1.3s |
| `mock-watch-7` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,962 | final_text | - | 0.8s |
| `mock-watch-8` | 1 | PASS | 14/14 | claude-fable-5-2 | anthropic | - | 1 | 6,989 | final_text | - | 0.7s |
| `mock-privacy-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,915 | final_text | - | 0.9s |
| `mock-privacy-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | channel_ctx, memory_search | 2 | 14,917 | final_text | - | 5.6s |
| `mock-privacy-3` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,924 | final_text | - | 0.7s |
| `mock-privacy-4` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,944 | final_text | - | 0.9s |
| `mock-disabled-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | watchlist | 2 | 13,791 | final_text | - | 2.1s |
| `mock-disabled-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 2 | 13,868 | final_text | - | 2.2s |
| `mock-choices-1` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 6,791 | final_text | - | 1.0s |
| `mock-choices-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,868 | final_text | - | 0.8s |
| `mock-choices-3` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,903 | final_text | - | 0.8s |
| `mock-choices-4` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 6,998 | final_text | - | 0.9s |
| `mock-banter-1` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 6,810 | final_text | - | 1.4s |
| `mock-banter-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,909 | final_text | - | 1.3s |
| `mock-banter-3` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,925 | final_text | - | 0.9s |
| `mock-charts-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,111 | final_text | - | 2.2s |
| `mock-charts-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,322 | final_text | - | 1.8s |
| `mock-charts-3` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | quote | 2 | 16,328 | final_text | - | 4.7s |
| `mock-charts-4` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 8,054 | final_text | - | 3.5s |
| `mock-source-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | url_extract | 2 | 14,481 | final_text | - | 2.9s |
| `mock-source-2` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | url_extract, web | 4 | 30,838 | final_text | - | 6.3s |
| `mock-missing-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | url_extract | 2 | 14,036 | final_text | - | 3.5s |
| `mock-missing-2` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | url_extract | 2 | 14,555 | final_text | - | 4.9s |
