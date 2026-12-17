# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:58:06.714433+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `d584fbdcea2f40f8872aad879dd3c1f2`
- Manifest version: `39`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:57:40.022970+00:00`
- Runtime: `26.6s`
- Pass rate: `11/12` (91.7%)
- Check score: `140/141` (99.3%)
- End-to-end latency: avg `1732ms`, p50 `1851ms`, p90 `2316ms`, max `2630ms`
- Agent averages: reply `1732ms`, turns `1`, tools `0`, tokens `6601`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-correction-1` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,623 | final_text | - | 2.1s |
| `fixture-chat-correction-1` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,681 | final_text | - | 2.3s |
| `fixture-chat-correction-1` | 3 | FAIL | 11/12 | claude-opus-5-5 | anthropic | - | 1 | 6,734 | final_text | - | 2.6s |
| `fixture-chat-correction-2` | 1 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,600 | final_text | - | 1.9s |
| `fixture-chat-correction-2` | 2 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,567 | final_text | - | 1.4s |
| `fixture-chat-correction-2` | 3 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,540 | final_text | - | 0.7s |
| `fixture-chat-correction-3` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,683 | final_text | - | 2.0s |
| `fixture-chat-correction-3` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,595 | final_text | - | 1.5s |
| `fixture-chat-correction-3` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,537 | final_text | - | 0.9s |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,577 | final_text | - | 2.1s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,531 | final_text | - | 1.4s |
| `fixture-chat-revenue` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,541 | final_text | - | 1.9s |

## Failures and errors

- `fixture-chat-correction-1` attempt 3: answer:forbidden:1: forbidden pattern '\\bfri(?:day)?\\b|\\b9(?:\\b|pm)|\\bnot\\s*[* ]*7(?:\\b|pm)' was found
