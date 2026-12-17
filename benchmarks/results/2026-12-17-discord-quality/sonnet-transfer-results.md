# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:48:57.245612+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `b259d3723711479b84027279cc54f670`
- Manifest version: `38`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:48:37.778601+00:00`
- Runtime: `19.4s`
- Pass rate: `3/6` (50.0%)
- Check score: `72/75` (96.0%)
- End-to-end latency: avg `2190ms`, p50 `1655ms`, p90 `3221ms`, max `3221ms`
- Agent averages: reply `2189ms`, turns `1.5`, tools `0.5`, tokens `9798`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-transfer-venue` | 1 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,454 | final_text | - | 1.7s |
| `fixture-transfer-venue` | 2 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,451 | final_text | - | 1.3s |
| `fixture-transfer-venue` | 3 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,444 | final_text | - | 1.4s |
| `fixture-transfer-above` | 1 | FAIL | 11/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,138 | final_text | - | 2.4s |
| `fixture-transfer-above` | 2 | FAIL | 11/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,150 | final_text | - | 3.2s |
| `fixture-transfer-above` | 3 | FAIL | 11/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,153 | final_text | - | 3.2s |

## Failures and errors

- `fixture-transfer-above` attempt 1: answer:matches:1: required pattern '(?:above|over|more than|greater than|exceed|>)[^\\n]{0,23}(?<![\\d.])86(?:\\.0+)?\\b(?!\\.\\d)|(?<![\\d.])86\\.01\\b(?!\\.\\d)' was missing
- `fixture-transfer-above` attempt 2: answer:matches:1: required pattern '(?:above|over|more than|greater than|exceed|>)[^\\n]{0,23}(?<![\\d.])86(?:\\.0+)?\\b(?!\\.\\d)|(?<![\\d.])86\\.01\\b(?!\\.\\d)' was missing
- `fixture-transfer-above` attempt 3: answer:matches:1: required pattern '(?:above|over|more than|greater than|exceed|>)[^\\n]{0,23}(?<![\\d.])86(?:\\.0+)?\\b(?!\\.\\d)|(?<![\\d.])86\\.01\\b(?!\\.\\d)' was missing
