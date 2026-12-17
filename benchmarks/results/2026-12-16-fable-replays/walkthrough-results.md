# Benchmark Results

Revision: `9a701f9 + working tree`
Captured: `2026-12-17T03:11:49.979121+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `b0fbcadcf6f54dafb645753ff531e822`
- Manifest version: `36`
- Mode: `fixtures`
- Started: `2026-12-17T03:11:42.319166+00:00`
- Runtime: `7.6s`
- Pass rate: `0/3` (0.0%)
- Check score: `33/36` (91.7%)
- End-to-end latency: avg `2538ms`, p50 `2483ms`, p90 `2662ms`, max `2662ms`
- Agent averages: reply `2538ms`, turns `1`, tools `0`, tokens `6841`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-style-depth` | 1 | FAIL | 11/12 | claude-fable-5-2 | anthropic | - | 1 | 6,826 | final_text | - | 2.5s |
| `fixture-style-depth` | 2 | FAIL | 11/12 | claude-fable-5-2 | anthropic | - | 1 | 6,885 | final_text | - | 2.7s |
| `fixture-style-depth` | 3 | FAIL | 11/12 | claude-fable-5-2 | anthropic | - | 1 | 6,813 | final_text | - | 2.5s |

## Failures and errors

- `fixture-style-depth` attempt 1: answer:max_chars: answer length was 1497; limit is 1400
- `fixture-style-depth` attempt 2: answer:max_chars: answer length was 1657; limit is 1400
- `fixture-style-depth` attempt 3: answer:max_chars: answer length was 1428; limit is 1400
