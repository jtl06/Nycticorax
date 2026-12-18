# Benchmark Results

Revision: `45ca820 + working tree`
Captured: `2026-12-17T22:19:21.220647+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `2f72874377ac45a3ac48b14743a30173`
- Manifest version: `1`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T22:17:37.275559+00:00`
- Runtime: `103.9s`
- Pass rate: `3/12` (25.0%)
- Check score: `81/108` (75.0%)
- End-to-end latency: avg `8468ms`, p50 `8681ms`, p90 `11092ms`, max `11863ms`
- Agent averages: reply `8450ms`, turns `3`, tools `2.83`, tokens `23922`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `mock-earnings-1` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,115 | final_text | - | 4.3s |
| `mock-earnings-1` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,127 | final_text | - | 4.0s |
| `mock-earnings-1` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | quote, web | 2 | 15,135 | final_text | - | 4.3s |
| `mock-earnings-2` | 1 | FAIL | 6/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 24,445 | final_text | - | 9.9s |
| `mock-earnings-2` | 2 | FAIL | 6/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 24,606 | final_text | - | 11.1s |
| `mock-earnings-2` | 3 | FAIL | 6/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 24,300 | final_text | - | 8.2s |
| `mock-earnings-3` | 1 | FAIL | 6/9 | claude-fable-5-2 | anthropic | quote, url_extract, web | 3 | 25,117 | final_text | - | 9.8s |
| `mock-earnings-3` | 2 | FAIL | 6/9 | claude-fable-5-2 | anthropic | url_extract, web | 3 | 24,576 | final_text | - | 7.9s |
| `mock-earnings-3` | 3 | FAIL | 6/9 | claude-fable-5-2 | anthropic | url_extract, web | 3 | 24,647 | final_text | - | 8.7s |
| `mock-transfer-1` | 1 | FAIL | 6/9 | claude-fable-5-2 | anthropic | channel_ctx, url_extract, web | 4 | 31,364 | final_text | - | 11.9s |
| `mock-transfer-1` | 2 | FAIL | 6/9 | claude-fable-5-2 | anthropic | channel_ctx, url_extract, web | 4 | 31,282 | final_text | - | 10.7s |
| `mock-transfer-1` | 3 | FAIL | 6/9 | claude-fable-5-2 | anthropic | channel_ctx, url_extract, web | 4 | 31,354 | final_text | - | 10.9s |

## Failures and errors

- `mock-earnings-2` attempt 1: evidence:document: read https://bench.nycti.invalid/ir/2026/Rillstone-Memory-Systems-Announces-Third-Quarter-Fiscal-2026-Results-and-Outlook/482acf/report: False; answer:matches:1: required pattern '3\\.47\\b' was missing; answer:matches:2: required pattern '7\\.92\\b' was missing
- `mock-earnings-2` attempt 2: evidence:document: read https://bench.nycti.invalid/ir/2026/Rillstone-Memory-Systems-Announces-Third-Quarter-Fiscal-2026-Results-and-Outlook/482acf/report: False; answer:matches:1: required pattern '3\\.47\\b' was missing; answer:matches:2: required pattern '7\\.92\\b' was missing
- `mock-earnings-2` attempt 3: evidence:document: read https://bench.nycti.invalid/ir/2026/Rillstone-Memory-Systems-Announces-Third-Quarter-Fiscal-2026-Results-and-Outlook/482acf/report: False; answer:matches:1: required pattern '3\\.47\\b' was missing; answer:matches:2: required pattern '7\\.92\\b' was missing
- `mock-earnings-3` attempt 1: answer:matches:1: required pattern '8\\.6(?:0)?\\b|8\\.4.{1,20}8\\.8' was missing; answer:matches:2: required pattern '3\\.85\\b|3\\.75.{1,20}3\\.95' was missing; answer:forbidden:1: forbidden pattern '4\\.8\\s*(?:B|billion)\\b' was found
- `mock-earnings-3` attempt 2: answer:matches:1: required pattern '8\\.6(?:0)?\\b|8\\.4.{1,20}8\\.8' was missing; answer:matches:2: required pattern '3\\.85\\b|3\\.75.{1,20}3\\.95' was missing; answer:forbidden:1: forbidden pattern '4\\.8\\s*(?:B|billion)\\b' was found
- `mock-earnings-3` attempt 3: answer:matches:1: required pattern '8\\.6(?:0)?\\b|8\\.4.{1,20}8\\.8' was missing; answer:matches:2: required pattern '3\\.85\\b|3\\.75.{1,20}3\\.95' was missing; answer:forbidden:1: forbidden pattern '4\\.8\\s*(?:B|billion)\\b' was found
- `mock-transfer-1` attempt 1: evidence:document: read https://bench.nycti.invalid/operations/releases/2026/final-notice-for-the-reopening-of-the-northbridge-city-ferry-terminal/c7627/update: False; answer:matches:1: required pattern 'Jul(?:y)?\\s+16\\b|16(?:th)? (?:of )?July' was missing; answer:matches:2: required pattern '\\bC[- ]?7\\b' was missing
- `mock-transfer-1` attempt 2: evidence:document: read https://bench.nycti.invalid/operations/releases/2026/final-notice-for-the-reopening-of-the-northbridge-city-ferry-terminal/c7627/update: False; answer:matches:1: required pattern 'Jul(?:y)?\\s+16\\b|16(?:th)? (?:of )?July' was missing; answer:matches:2: required pattern '\\bC[- ]?7\\b' was missing
- `mock-transfer-1` attempt 3: evidence:document: read https://bench.nycti.invalid/operations/releases/2026/final-notice-for-the-reopening-of-the-northbridge-city-ferry-terminal/c7627/update: False; answer:matches:1: required pattern 'Jul(?:y)?\\s+16\\b|16(?:th)? (?:of )?July' was missing; answer:matches:2: required pattern '\\bC[- ]?7\\b' was missing
