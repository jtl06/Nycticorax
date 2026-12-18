# Benchmark Results

Revision: `45ca820 + working tree`
Captured: `2026-12-17T22:21:20.095840+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `a91c7b6be9894f11922b5dcd7a1d2719`
- Manifest version: `1`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T22:20:06.869360+00:00`
- Runtime: `73.2s`
- Pass rate: `6/12` (50.0%)
- Check score: `102/108` (94.4%)
- End-to-end latency: avg `5194ms`, p50 `4029ms`, p90 `9385ms`, max `10215ms`
- Agent averages: reply `5173ms`, turns `2.25`, tools `2`, tokens `17626`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-earnings-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,096 | final_text | - | 4.0s |
| `mock-earnings-1` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,113 | final_text | - | 3.6s |
| `mock-earnings-1` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,114 | final_text | - | 3.9s |
| `mock-earnings-2` | 1 | FAIL | 8/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 25,036 | final_text | - | 10.2s |
| `mock-earnings-2` | 2 | FAIL | 8/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 25,035 | final_text | - | 9.4s |
| `mock-earnings-2` | 3 | FAIL | 8/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 24,976 | final_text | - | 9.0s |
| `mock-earnings-3` | 1 | FAIL | 8/9 | claude-fable-5-2 | anthropic | - | 1 | 7,185 | final_text | - | 1.3s |
| `mock-earnings-3` | 2 | FAIL | 8/9 | claude-fable-5-2 | anthropic | - | 1 | 7,190 | final_text | - | 0.8s |
| `mock-earnings-3` | 3 | FAIL | 8/9 | claude-fable-5-2 | anthropic | - | 1 | 7,183 | final_text | - | 0.9s |
| `mock-transfer-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | channel_ctx, url_extract, web | 3 | 23,185 | final_text | - | 6.1s |
| `mock-transfer-1` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | channel_ctx, url_extract, web | 3 | 23,183 | final_text | - | 6.3s |
| `mock-transfer-1` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | channel_ctx, url_extract, web | 3 | 23,216 | final_text | - | 6.7s |

## Failures and errors

- `mock-earnings-2` attempt 1: answer:matches:2: required pattern '7\\.92\\b' was missing
- `mock-earnings-2` attempt 2: answer:matches:2: required pattern '7\\.92\\b' was missing
- `mock-earnings-2` attempt 3: answer:matches:2: required pattern '7\\.92\\b' was missing
- `mock-earnings-3` attempt 1: answer:matches:1: required pattern '8\\.6(?:0)?\\b|8\\.4.{1,20}8\\.8' was missing
- `mock-earnings-3` attempt 2: answer:matches:1: required pattern '8\\.6(?:0)?\\b|8\\.4.{1,20}8\\.8' was missing
- `mock-earnings-3` attempt 3: answer:matches:1: required pattern '8\\.6(?:0)?\\b|8\\.4.{1,20}8\\.8' was missing
