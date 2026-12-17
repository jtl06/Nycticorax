# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:58:49.428589+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `d1cf76a41aca447ca52be01308017982`
- Manifest version: `39`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:58:20.199939+00:00`
- Runtime: `29.2s`
- Pass rate: `10/12` (83.3%)
- Check score: `138/141` (97.9%)
- End-to-end latency: avg `1749ms`, p50 `1709ms`, p90 `2788ms`, max `3461ms`
- Agent averages: reply `1748ms`, turns `1.08`, tools `0.08`, tokens `7201`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-correction-1` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,674 | final_text | - | 2.4s |
| `fixture-chat-correction-1` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,775 | final_text | - | 2.8s |
| `fixture-chat-correction-1` | 3 | FAIL | 10/12 | claude-sonnet-5-5 | anthropic | channel_ctx | 2 | 13,868 | final_text | - | 3.5s |
| `fixture-chat-correction-2` | 1 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,559 | final_text | - | 0.9s |
| `fixture-chat-correction-2` | 2 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,572 | final_text | - | 0.9s |
| `fixture-chat-correction-2` | 3 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,599 | final_text | - | 1.9s |
| `fixture-chat-correction-3` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,579 | final_text | - | 1.0s |
| `fixture-chat-correction-3` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,602 | final_text | - | 0.9s |
| `fixture-chat-correction-3` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,619 | final_text | - | 1.0s |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,524 | final_text | - | 1.9s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,514 | final_text | - | 1.7s |
| `fixture-chat-revenue` | 3 | FAIL | 11/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,531 | final_text | - | 2.1s |

## Failures and errors

- `fixture-chat-correction-1` attempt 3: answer:max_chars: answer length was 170; limit is 135; tool:max_calls: tool call count was 1; limit is 0
- `fixture-chat-revenue` attempt 3: answer:max_chars: answer length was 245; limit is 240
