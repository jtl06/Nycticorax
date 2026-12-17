# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:54:39.442054+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `eaf85c1a337a461ebe39098976d43318`
- Manifest version: `39`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:53:34.286472+00:00`
- Runtime: `65.0s`
- Pass rate: `21/21` (100.0%)
- Check score: `255/255` (100.0%)
- End-to-end latency: avg `2464ms`, p50 `2430ms`, p90 `3272ms`, max `4950ms`
- Agent averages: reply `2463ms`, turns `1.33`, tools `0.33`, tokens `8889`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-correction-1` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,589 | final_text | - | 2.4s |
| `fixture-chat-correction-1` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,584 | final_text | - | 3.9s |
| `fixture-chat-correction-1` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,576 | final_text | - | 2.4s |
| `fixture-chat-correction-2` | 1 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,544 | final_text | - | 1.2s |
| `fixture-chat-correction-2` | 2 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,564 | final_text | - | 1.8s |
| `fixture-chat-correction-2` | 3 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,541 | final_text | - | 1.6s |
| `fixture-chat-correction-3` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,561 | final_text | - | 1.3s |
| `fixture-chat-correction-3` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,577 | final_text | - | 1.5s |
| `fixture-chat-correction-3` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,496 | final_text | - | 1.0s |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,535 | final_text | - | 1.8s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,572 | final_text | - | 2.3s |
| `fixture-chat-revenue` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,526 | final_text | - | 1.7s |
| `fixture-chat-cap-threshold` | 1 | PASS | 13/13 | claude-opus-5-5 | anthropic | quote | 2 | 13,460 | final_text | - | 3.0s |
| `fixture-chat-cap-threshold` | 2 | PASS | 13/13 | claude-opus-5-5 | anthropic | quote | 2 | 13,489 | final_text | - | 3.0s |
| `fixture-chat-cap-threshold` | 3 | PASS | 13/13 | claude-opus-5-5 | anthropic | quote | 2 | 13,489 | final_text | - | 3.3s |
| `fixture-transfer-venue` | 1 | PASS | 13/13 | claude-opus-5-5 | anthropic | channel_ctx | 2 | 13,903 | final_text | - | 5.0s |
| `fixture-transfer-venue` | 2 | PASS | 13/13 | claude-opus-5-5 | anthropic | - | 1 | 6,626 | final_text | - | 2.5s |
| `fixture-transfer-venue` | 3 | PASS | 13/13 | claude-opus-5-5 | anthropic | - | 1 | 6,670 | final_text | - | 2.8s |
| `fixture-transfer-above` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 13,454 | final_text | - | 3.1s |
| `fixture-transfer-above` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 13,457 | final_text | - | 3.3s |
| `fixture-transfer-above` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 13,446 | final_text | - | 2.9s |
