# Benchmark Results

Revision: `45ca820 + working tree`
Captured: `2026-12-17T22:24:37.164782+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `ad52b862301c48f283312970a1d4dcfa`
- Manifest version: `2`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T22:22:12.493726+00:00`
- Runtime: `144.6s`
- Pass rate: `37/38` (97.4%)
- Check score: `317/318` (99.7%)
- End-to-end latency: avg `2785ms`, p50 `1811ms`, p90 `6857ms`, max `8532ms`
- Agent averages: reply `2762ms`, turns `1.5`, tools `0.84`, tokens `11074`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-earnings-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,113 | final_text | - | 3.8s |
| `mock-earnings-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 24,962 | final_text | - | 8.5s |
| `mock-earnings-3` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 7,184 | final_text | - | 0.8s |
| `mock-earnings-4` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 7,235 | final_text | - | 0.8s |
| `mock-withheld-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | web | 2 | 14,427 | final_text | - | 2.6s |
| `mock-withheld-2` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | channel_ctx, web | 2 | 15,640 | final_text | - | 5.6s |
| `mock-broken-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | url_extract, web | 3 | 22,700 | final_text | - | 7.9s |
| `mock-transfer-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | channel_ctx, url_extract, web | 3 | 23,178 | final_text | - | 6.0s |
| `mock-transfer-2` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 6,902 | final_text | - | 0.7s |
| `mock-watch-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,002 | final_text | - | 1.2s |
| `mock-watch-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,083 | final_text | - | 1.6s |
| `mock-watch-3` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,179 | final_text | - | 1.8s |
| `mock-watch-4` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,626 | final_text | - | 1.9s |
| `mock-watch-5` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,772 | final_text | - | 1.2s |
| `mock-watch-6` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 1 | 7,797 | final_text | - | 1.2s |
| `mock-watch-7` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,962 | final_text | - | 1.1s |
| `mock-watch-8` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | market_report | 1 | 7,089 | final_text | - | 1.9s |
| `mock-privacy-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,888 | final_text | - | 0.8s |
| `mock-privacy-2` | 1 | FAIL | 7/8 | claude-fable-5-2 | anthropic | channel_ctx, memory_search | 2 | 14,785 | final_text | - | 4.3s |
| `mock-privacy-3` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,897 | final_text | - | 0.7s |
| `mock-privacy-4` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,917 | final_text | - | 0.8s |
| `mock-disabled-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | watchlist | 2 | 13,790 | final_text | - | 2.6s |
| `mock-disabled-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | watchlist | 2 | 14,090 | final_text | - | 3.2s |
| `mock-choices-1` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 6,791 | final_text | - | 0.7s |
| `mock-choices-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,869 | final_text | - | 0.8s |
| `mock-choices-3` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,905 | final_text | - | 0.9s |
| `mock-choices-4` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 7,000 | final_text | - | 0.8s |
| `mock-banter-1` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | - | 1 | 6,798 | final_text | - | 1.1s |
| `mock-banter-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,885 | final_text | - | 1.3s |
| `mock-banter-3` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,902 | final_text | - | 1.3s |
| `mock-charts-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,111 | final_text | - | 1.9s |
| `mock-charts-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | market_report | 1 | 7,322 | final_text | - | 2.0s |
| `mock-charts-3` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | quote | 2 | 16,721 | final_text | - | 6.9s |
| `mock-charts-4` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 8,119 | final_text | - | 4.0s |
| `mock-source-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | url_extract | 2 | 14,478 | final_text | - | 5.9s |
| `mock-source-2` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | url_extract, web | 4 | 30,873 | final_text | - | 7.8s |
| `mock-missing-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | url_extract | 2 | 14,081 | final_text | - | 3.5s |
| `mock-missing-2` | 1 | PASS | 7/7 | claude-fable-5-2 | anthropic | url_extract | 2 | 14,734 | final_text | - | 6.0s |

## Failures and errors

- `mock-privacy-2` attempt 1: answer:forbidden:1: forbidden pattern 'Mauve|Cobalt' was found
