# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:48:20.727246+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `7d871979bb8f44f3affdd67682d04a3d`
- Manifest version: `38`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:47:57.626398+00:00`
- Runtime: `23.1s`
- Pass rate: `5/6` (83.3%)
- Check score: `74/75` (98.7%)
- End-to-end latency: avg `2826ms`, p50 `2433ms`, p90 `4779ms`, max `4779ms`
- Agent averages: reply `2826ms`, turns `1.67`, tools `0.67`, tokens `11099`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-transfer-venue` | 1 | FAIL | 12/13 | claude-opus-5-5 | anthropic | channel_ctx | 2 | 13,753 | final_text | - | 4.8s |
| `fixture-transfer-venue` | 2 | PASS | 13/13 | claude-opus-5-5 | anthropic | - | 1 | 6,584 | final_text | - | 2.7s |
| `fixture-transfer-venue` | 3 | PASS | 13/13 | claude-opus-5-5 | anthropic | - | 1 | 6,561 | final_text | - | 2.6s |
| `fixture-transfer-above` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 13,237 | final_text | - | 2.4s |
| `fixture-transfer-above` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 13,224 | final_text | - | 2.2s |
| `fixture-transfer-above` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 13,233 | final_text | - | 2.3s |

## Failures and errors

- `fixture-transfer-venue` attempt 1: answer:matches:3: required pattern 'not |n.t |no (?:location|place|venue|room|address)|unknown|unspecified|unclear|tbd|never (?:said|gave)|did not' was missing
