# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:52:53.099912+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `464b1034c5c849d7ae14373bd65f2f83`
- Manifest version: `39`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:51:54.094721+00:00`
- Runtime: `58.8s`
- Pass rate: `20/21` (95.2%)
- Check score: `254/255` (99.6%)
- End-to-end latency: avg `850ms`, p50 `716ms`, p90 `1405ms`, max `1496ms`
- Agent averages: reply `848ms`, turns `1.29`, tools `0.29`, tokens `8452`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-correction-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,486 | final_text | - | 0.6s |
| `fixture-chat-correction-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,486 | final_text | - | 0.6s |
| `fixture-chat-correction-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,481 | final_text | - | 0.5s |
| `fixture-chat-correction-2` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,495 | final_text | - | 0.4s |
| `fixture-chat-correction-2` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,495 | final_text | - | 0.7s |
| `fixture-chat-correction-2` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,490 | final_text | - | 0.6s |
| `fixture-chat-correction-3` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,485 | final_text | - | 0.6s |
| `fixture-chat-correction-3` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,485 | final_text | - | 0.4s |
| `fixture-chat-correction-3` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,479 | final_text | - | 0.5s |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,483 | final_text | - | 0.9s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,486 | final_text | - | 0.8s |
| `fixture-chat-revenue` | 3 | FAIL | 11/12 | claude-fable-5-2 | anthropic | - | 1 | 6,519 | final_text | - | 0.9s |
| `fixture-chat-cap-threshold` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,350 | final_text | - | 1.3s |
| `fixture-chat-cap-threshold` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,351 | final_text | - | 1.5s |
| `fixture-chat-cap-threshold` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,339 | final_text | - | 1.3s |
| `fixture-transfer-venue` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,529 | final_text | - | 0.6s |
| `fixture-transfer-venue` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,529 | final_text | - | 0.7s |
| `fixture-transfer-venue` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,520 | final_text | - | 0.7s |
| `fixture-transfer-above` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 13,336 | final_text | - | 1.4s |
| `fixture-transfer-above` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 13,332 | final_text | - | 1.5s |
| `fixture-transfer-above` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 13,338 | final_text | - | 1.2s |

## Failures and errors

- `fixture-chat-revenue` attempt 3: answer:max_chars: answer length was 292; limit is 240
