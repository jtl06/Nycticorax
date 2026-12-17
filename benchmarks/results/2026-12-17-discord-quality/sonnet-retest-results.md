# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:56:31.951464+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `a8a15748fa0e42399a631e5a951edb5d`
- Manifest version: `39`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:54:44.224691+00:00`
- Runtime: `107.7s`
- Pass rate: `26/30` (86.7%)
- Check score: `380/384` (99.0%)
- End-to-end latency: avg `2805ms`, p50 `2263ms`, p90 `5004ms`, max `7125ms`
- Agent averages: reply `2804ms`, turns `1.53`, tools `0.77`, tokens `10713`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-correction-1` | 1 | FAIL | 11/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,649 | final_text | - | 2.1s |
| `fixture-chat-correction-1` | 2 | FAIL | 11/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,628 | final_text | - | 1.8s |
| `fixture-chat-correction-1` | 3 | FAIL | 11/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,677 | final_text | - | 2.3s |
| `fixture-chat-correction-2` | 1 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,574 | final_text | - | 1.6s |
| `fixture-chat-correction-2` | 2 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,560 | final_text | - | 1.3s |
| `fixture-chat-correction-2` | 3 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,573 | final_text | - | 1.6s |
| `fixture-chat-correction-3` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,597 | final_text | - | 1.0s |
| `fixture-chat-correction-3` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,590 | final_text | - | 1.3s |
| `fixture-chat-correction-3` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,603 | final_text | - | 1.7s |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,500 | final_text | - | 2.3s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,503 | final_text | - | 1.7s |
| `fixture-chat-revenue` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,502 | final_text | - | 2.3s |
| `fixture-chat-downgrade` | 1 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,307 | final_text | - | 3.5s |
| `fixture-chat-downgrade` | 2 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,311 | final_text | - | 3.5s |
| `fixture-chat-downgrade` | 3 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,317 | final_text | - | 3.8s |
| `fixture-chat-intraday-1` | 1 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 15,215 | final_text | - | 5.9s |
| `fixture-chat-intraday-1` | 2 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 15,190 | final_text | - | 6.1s |
| `fixture-chat-intraday-1` | 3 | FAIL | 15/16 | claude-sonnet-5-5 | anthropic | calc, price_hist, quote | 3 | 23,685 | final_text | - | 7.1s |
| `fixture-chat-intraday-2` | 1 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | price_hist | 2 | 14,937 | final_text | - | 3.6s |
| `fixture-chat-intraday-2` | 2 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | price_hist | 2 | 14,941 | final_text | - | 4.6s |
| `fixture-chat-intraday-2` | 3 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 15,506 | final_text | - | 5.0s |
| `fixture-chat-cap-threshold` | 1 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,423 | final_text | - | 3.1s |
| `fixture-chat-cap-threshold` | 2 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,414 | final_text | - | 3.4s |
| `fixture-chat-cap-threshold` | 3 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,414 | final_text | - | 2.9s |
| `fixture-transfer-venue` | 1 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,542 | final_text | - | 0.9s |
| `fixture-transfer-venue` | 2 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,551 | final_text | - | 1.1s |
| `fixture-transfer-venue` | 3 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,546 | final_text | - | 1.2s |
| `fixture-transfer-above` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,377 | final_text | - | 2.6s |
| `fixture-transfer-above` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,383 | final_text | - | 2.8s |
| `fixture-transfer-above` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,382 | final_text | - | 2.3s |

## Failures and errors

- `fixture-chat-correction-1` attempt 1: answer:max_chars: answer length was 162; limit is 135
- `fixture-chat-correction-1` attempt 2: answer:forbidden:1: forbidden pattern '\\bfri(?:day)?\\b|\\b9(?:\\b|pm)|\\bnot\\s*[* ]*7(?:\\b|pm)' was found
- `fixture-chat-correction-1` attempt 3: answer:max_chars: answer length was 139; limit is 135
- `fixture-chat-intraday-1` attempt 3: metric:max:agent_total_tokens: observed 23685; required at most 20000
