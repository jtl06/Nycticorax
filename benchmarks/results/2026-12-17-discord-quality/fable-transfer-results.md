# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:49:27.969493+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `3a2592b8bb8b4288afab266597860c7a`
- Manifest version: `38`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:49:01.524811+00:00`
- Runtime: `26.4s`
- Pass rate: `5/6` (83.3%)
- Check score: `74/75` (98.7%)
- End-to-end latency: avg `1671ms`, p50 `1386ms`, p90 `2235ms`, max `2235ms`
- Agent averages: reply `1670ms`, turns `2`, tools `1`, tokens `13417`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-transfer-venue` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,633 | final_text | - | 2.1s |
| `fixture-transfer-venue` | 2 | FAIL | 12/13 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,674 | final_text | - | 2.0s |
| `fixture-transfer-venue` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | channel_ctx | 2 | 13,797 | final_text | - | 2.2s |
| `fixture-transfer-above` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 13,132 | final_text | - | 1.4s |
| `fixture-transfer-above` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 13,132 | final_text | - | 1.1s |
| `fixture-transfer-above` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 13,133 | final_text | - | 1.2s |

## Failures and errors

- `fixture-transfer-venue` attempt 2: answer:matches:3: required pattern 'not |n.t |no (?:location|place|venue|room|address)|unknown|unspecified|unclear|tbd|never (?:said|gave)|did not' was missing
