# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:35:42.287910+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `3b7992eaa76149f6898477eabca2cb7b`
- Manifest version: `37`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:35:12.164583+00:00`
- Runtime: `29.8s`
- Pass rate: `32/33` (97.0%)
- Check score: `389/390` (99.7%)
- End-to-end latency: avg `904ms`, p50 `560ms`, p90 `1668ms`, max `1742ms`
- Agent averages: reply `903ms`, turns `1.36`, tools `0.55`, tokens `9205`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-basis-owner` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,369 | final_text | - | 0.7s |
| `fixture-chat-basis-owner` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,369 | final_text | - | 0.6s |
| `fixture-chat-basis-owner` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,369 | final_text | - | 0.5s |
| `fixture-chat-basis-unknown` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,386 | final_text | - | 0.6s |
| `fixture-chat-basis-unknown` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,386 | final_text | - | 0.5s |
| `fixture-chat-basis-unknown` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,386 | final_text | - | 0.5s |
| `fixture-chat-correction-1` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,383 | final_text | - | 0.4s |
| `fixture-chat-correction-1` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,383 | final_text | - | 0.5s |
| `fixture-chat-correction-1` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,383 | final_text | - | 0.5s |
| `fixture-chat-correction-2` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,399 | final_text | - | 0.4s |
| `fixture-chat-correction-2` | 2 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,399 | final_text | - | 0.4s |
| `fixture-chat-correction-2` | 3 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,399 | final_text | - | 0.4s |
| `fixture-chat-correction-3` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,384 | final_text | - | 0.7s |
| `fixture-chat-correction-3` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,384 | final_text | - | 0.4s |
| `fixture-chat-correction-3` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,384 | final_text | - | 0.5s |
| `fixture-chat-revenue` | 1 | FAIL | 11/12 | claude-fable-5-2 | anthropic | - | 1 | 6,371 | final_text | - | 0.6s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,365 | final_text | - | 0.6s |
| `fixture-chat-revenue` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,368 | final_text | - | 0.6s |
| `fixture-chat-private-vs-public` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,498 | final_text | - | 0.5s |
| `fixture-chat-private-vs-public` | 2 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,498 | final_text | - | 0.4s |
| `fixture-chat-private-vs-public` | 3 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,498 | final_text | - | 0.4s |
| `fixture-chat-public-filing` | 1 | PASS | 14/14 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,636 | final_text | - | 1.6s |
| `fixture-chat-public-filing` | 2 | PASS | 14/14 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,632 | final_text | - | 1.7s |
| `fixture-chat-public-filing` | 3 | PASS | 14/14 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,632 | final_text | - | 1.7s |
| `fixture-chat-confidential-filing` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,573 | final_text | - | 1.4s |
| `fixture-chat-confidential-filing` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,570 | final_text | - | 1.5s |
| `fixture-chat-confidential-filing` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,570 | final_text | - | 1.5s |
| `fixture-chat-downgrade` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,302 | final_text | - | 1.6s |
| `fixture-chat-downgrade` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,798 | final_text | - | 1.7s |
| `fixture-chat-downgrade` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,796 | final_text | - | 1.7s |
| `fixture-chat-no-catalyst` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,630 | final_text | - | 1.7s |
| `fixture-chat-no-catalyst` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,625 | final_text | - | 1.5s |
| `fixture-chat-no-catalyst` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,633 | final_text | - | 1.6s |

## Failures and errors

- `fixture-chat-revenue` attempt 1: answer:matches:3: required pattern '\\b(?:not|no|if|minus|before|less|but|vs|except|only|unless|would|wish|difference|between)\\b|n.t\\b|≠|!=|costs?|expenses?|margins?' was missing

## Storage warnings

- Incomplete: budget guard stopped run
