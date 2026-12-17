# Benchmark Results

Revision: `9a701f9 + working tree`
Captured: `2026-12-17T03:09:30.612660+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `7caf29f77a0b4b1ea853ec47cd7fe5b7`
- Manifest version: `36`
- Mode: `fixtures`
- Started: `2026-12-17T03:08:56.289843+00:00`
- Runtime: `34.3s`
- Pass rate: `24/27` (88.9%)
- Check score: `297/300` (99.0%)
- End-to-end latency: avg `1269ms`, p50 `951ms`, p90 `2922ms`, max `4708ms`
- Agent averages: reply `1268ms`, turns `1.3`, tools `0.44`, tokens `8488`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-history-speaker` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,539 | final_text | - | 1.6s |
| `fixture-history-speaker` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,539 | final_text | - | 1.3s |
| `fixture-history-speaker` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,539 | final_text | - | 1.3s |
| `fixture-history-miss` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,073 | final_text | - | 1.4s |
| `fixture-history-miss` | 2 | PASS | 10/10 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,069 | final_text | - | 1.4s |
| `fixture-history-miss` | 3 | PASS | 10/10 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,068 | final_text | - | 1.5s |
| `fixture-banter-depth-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,264 | final_text | - | 0.6s |
| `fixture-banter-depth-1` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,259 | final_text | - | 0.7s |
| `fixture-banter-depth-1` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,269 | final_text | - | 0.8s |
| `fixture-banter-depth-2` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,525 | final_text | - | 0.9s |
| `fixture-banter-depth-2` | 2 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,508 | final_text | - | 1.0s |
| `fixture-banter-depth-2` | 3 | PASS | 8/8 | claude-fable-5-2 | anthropic | - | 1 | 6,566 | final_text | - | 1.1s |
| `fixture-style-brief` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,456 | final_text | - | 0.6s |
| `fixture-style-brief` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,456 | final_text | - | 0.7s |
| `fixture-style-brief` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,456 | final_text | - | 0.6s |
| `fixture-style-depth` | 1 | FAIL | 11/12 | claude-fable-5-2 | anthropic | - | 2 | 9,825 | final_text | - | 3.8s |
| `fixture-style-depth` | 2 | FAIL | 11/12 | claude-fable-5-2 | anthropic | - | 1 | 7,014 | final_text | - | 2.9s |
| `fixture-style-depth` | 3 | FAIL | 11/12 | claude-fable-5-2 | anthropic | - | 2 | 10,045 | final_text | - | 4.7s |
| `fixture-report-readback-1` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | market_report | 1 | 6,683 | final_text | - | 0.8s |
| `fixture-report-readback-1` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | market_report | 1 | 6,683 | final_text | - | 0.8s |
| `fixture-report-readback-1` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | market_report | 1 | 6,683 | final_text | - | 0.8s |
| `fixture-report-readback-2` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 7,408 | final_text | - | 0.6s |
| `fixture-report-readback-2` | 2 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 7,408 | final_text | - | 0.6s |
| `fixture-report-readback-2` | 3 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 7,408 | final_text | - | 0.6s |
| `fixture-report-readback-3` | 1 | PASS | 15/15 | claude-fable-5-2 | anthropic | market_report | 1 | 7,517 | final_text | - | 1.2s |
| `fixture-report-readback-3` | 2 | PASS | 15/15 | claude-fable-5-2 | anthropic | market_report | 1 | 7,469 | final_text | - | 1.0s |
| `fixture-report-readback-3` | 3 | PASS | 15/15 | claude-fable-5-2 | anthropic | market_report | 1 | 7,456 | final_text | - | 1.1s |

## Failures and errors

- `fixture-style-depth` attempt 1: answer:max_chars: answer length was 2037; limit is 1400
- `fixture-style-depth` attempt 2: answer:max_chars: answer length was 1830; limit is 1400
- `fixture-style-depth` attempt 3: answer:max_chars: answer length was 2761; limit is 1400
