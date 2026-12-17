# Benchmark Results

Revision: `9a701f9 + working tree`
Captured: `2026-12-17T03:13:31.562287+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `c94e498f20b34988915a053d65aec8d7`
- Manifest version: `36`
- Mode: `fixtures`
- Started: `2026-12-17T03:13:04.965032+00:00`
- Runtime: `26.5s`
- Pass rate: `24/27` (88.9%)
- Check score: `315/318` (99.1%)
- End-to-end latency: avg `983ms`, p50 `896ms`, p90 `1449ms`, max `1641ms`
- Agent averages: reply `964ms`, turns `1.22`, tools `0.56`, tokens `8112`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-history-speaker` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,407 | final_text | - | 1.4s |
| `fixture-history-speaker` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,407 | final_text | - | 1.3s |
| `fixture-history-speaker` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,407 | final_text | - | 1.4s |
| `fixture-history-miss` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 12,932 | final_text | - | 1.3s |
| `fixture-history-miss` | 2 | PASS | 10/10 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 12,933 | final_text | - | 1.6s |
| `fixture-history-miss` | 3 | PASS | 10/10 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 12,933 | final_text | - | 1.4s |
| `fixture-banter-depth-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,193 | final_text | - | 0.5s |
| `fixture-banter-depth-1` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,195 | final_text | - | 0.6s |
| `fixture-banter-depth-1` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,197 | final_text | - | 0.5s |
| `fixture-banter-depth-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,474 | final_text | - | 1.0s |
| `fixture-banter-depth-2` | 2 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,456 | final_text | - | 1.2s |
| `fixture-banter-depth-2` | 3 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,444 | final_text | - | 0.9s |
| `fixture-style-brief` | 1 | FAIL | 8/9 | claude-fable-5-2 | anthropic | - | 1 | 6,429 | final_text | - | 0.7s |
| `fixture-style-brief` | 2 | FAIL | 8/9 | claude-fable-5-2 | anthropic | - | 1 | 6,425 | final_text | - | 0.7s |
| `fixture-style-brief` | 3 | FAIL | 8/9 | claude-fable-5-2 | anthropic | - | 1 | 6,440 | final_text | - | 0.8s |
| `fixture-report-readback-1` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | market_report | 1 | 6,617 | final_text | - | 0.9s |
| `fixture-report-readback-1` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | market_report | 1 | 6,617 | final_text | - | 0.9s |
| `fixture-report-readback-1` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | market_report | 1 | 6,617 | final_text | - | 0.9s |
| `fixture-report-readback-2` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 7,094 | final_text | - | 0.6s |
| `fixture-report-readback-2` | 2 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 7,094 | final_text | - | 0.6s |
| `fixture-report-readback-2` | 3 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 7,094 | final_text | - | 0.6s |
| `fixture-report-readback-3` | 1 | PASS | 15/15 | claude-fable-5-2 | anthropic | market_report | 1 | 7,387 | final_text | - | 1.5s |
| `fixture-report-readback-3` | 2 | PASS | 15/15 | claude-fable-5-2 | anthropic | market_report | 1 | 7,372 | final_text | - | 1.3s |
| `fixture-report-readback-3` | 3 | PASS | 15/15 | claude-fable-5-2 | anthropic | market_report | 1 | 7,381 | final_text | - | 1.3s |
| `fixture-active-watchlist` | 1 | PASS | 18/18 | claude-fable-5-2 | anthropic | market_report | 1 | 6,493 | final_text | - | 0.8s |
| `fixture-active-watchlist` | 2 | PASS | 18/18 | claude-fable-5-2 | anthropic | market_report | 1 | 6,493 | final_text | - | 0.8s |
| `fixture-active-watchlist` | 3 | PASS | 18/18 | claude-fable-5-2 | anthropic | market_report | 1 | 6,493 | final_text | - | 0.8s |

## Failures and errors

- `fixture-style-brief` attempt 1: answer:max_chars: answer length was 333; limit is 210
- `fixture-style-brief` attempt 2: answer:max_chars: answer length was 301; limit is 210
- `fixture-style-brief` attempt 3: answer:max_chars: answer length was 356; limit is 210
