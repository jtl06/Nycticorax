# Benchmark Results

Revision: `45ca820 + working tree`
Captured: `2026-12-17T22:14:53.032343+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `a40429b4c30c42b694b0b3de7ea91fd3`
- Manifest version: `1`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T22:14:29.938179+00:00`
- Runtime: `13.2s`
- Pass rate: `3/3` (100.0%)
- Check score: `27/27` (100.0%)
- End-to-end latency: avg `4398ms`, p50 `4284ms`, p90 `4804ms`, max `4804ms`
- Agent averages: reply `4362ms`, turns `2`, tools `2`, tokens `15137`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-earnings-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,144 | final_text | - | 4.8s |
| `mock-earnings-1` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,148 | final_text | - | 4.3s |
| `mock-earnings-1` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,120 | final_text | - | 4.1s |

## Storage warnings

- Incomplete: budget guard stopped run
