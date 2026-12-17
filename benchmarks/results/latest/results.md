# Benchmark Results

[Full three-model comparison and all 14 raw batches](../2026-12-17-discord-quality/results.md)

This last run is the two-turn Sonnet brevity smoke test only.

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:59:21.028893+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `d8fcbd3a20eb4847b3b44f8c38ae85ab`
- Manifest version: `39`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:59:16.696491+00:00`
- Runtime: `4.3s`
- Pass rate: `1/2` (50.0%)
- Check score: `18/19` (94.7%)
- End-to-end latency: avg `1461ms`, p50 `1285ms`, p90 `1637ms`, max `1637ms`
- Agent averages: reply `1458ms`, turns `1`, tools `0`, tokens `6506`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-banter-depth-1` | 1 | FAIL | 9/10 | claude-sonnet-5-5 | anthropic | - | 1 | 6,405 | final_text | - | 1.3s |
| `fixture-banter-depth-2` | 1 | PASS | 9/9 | claude-sonnet-5-5 | anthropic | - | 1 | 6,607 | final_text | - | 1.6s |

## Failures and errors

- `fixture-banter-depth-1` attempt 1: answer:max_chars: answer length was 227; limit is 180
