# Benchmark Results

Revision: `1f9ac5d + working tree`
Captured: `2026-12-19T21:40:26.854888+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `6a89510faa4e4630bc4852518cb97f2b`
- Manifest version: `5`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-19T21:40:13.520328+00:00`
- Runtime: `13.3s`
- Pass rate: `2/3` (66.7%)
- Check score: `25/27` (92.6%)
- End-to-end latency: avg `3344ms`, p50 `2175ms`, p90 `6462ms`, max `6462ms`
- Agent averages: reply `3291ms`, turns `1.67`, tools `1`, tokens `13559`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-rank-1` | 1 | PASS | 8/8 | claude-fable-5-2 | anthropic | market_report | 1 | 7,153 | final_text | - | 2.2s |
| `mock-rank-2` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | url_extract, web | 3 | 25,703 | final_text | - | 6.5s |
| `mock-rank-3` | 1 | FAIL | 7/9 | claude-fable-5-2 | anthropic | - | 1 | 7,822 | final_text | - | 1.4s |

## Failures and errors

- `mock-rank-3` attempt 1: answer:ranked_caps: USD billions: delivered []; expected [('AURX', 965), ('ORVI', 910), ('FENN', 730)]; answer:forbidden:1: forbidden pattern '\\b(?:AMD|MU|PAVO|JOLT|KIRN|RUVO|FYRA|BEXO|QORI|NARO|ZENV)\\b' was found
