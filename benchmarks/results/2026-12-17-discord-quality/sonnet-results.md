# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:47:40.684924+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `07c63ac807dd4e9eb819c1b5d4e4ded3`
- Manifest version: `37`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:43:39.801964+00:00`
- Runtime: `240.8s`
- Pass rate: `65/72` (90.3%)
- Check score: `893/903` (98.9%)
- End-to-end latency: avg `2257ms`, p50 `2152ms`, p90 `3965ms`, max `5364ms`
- Agent averages: reply `2251ms`, turns `1.46`, tools `0.81`, tokens `10117`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-basis-owner` | 1 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,369 | final_text | - | 1.1s |
| `fixture-chat-basis-owner` | 2 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,369 | final_text | - | 0.6s |
| `fixture-chat-basis-owner` | 3 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,367 | final_text | - | 0.7s |
| `fixture-chat-basis-unknown` | 1 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,385 | final_text | - | 1.0s |
| `fixture-chat-basis-unknown` | 2 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,385 | final_text | - | 1.0s |
| `fixture-chat-basis-unknown` | 3 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | - | 1 | 6,385 | final_text | - | 0.9s |
| `fixture-chat-correction-1` | 1 | FAIL | 10/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,555 | final_text | - | 2.2s |
| `fixture-chat-correction-1` | 2 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,527 | final_text | - | 1.9s |
| `fixture-chat-correction-1` | 3 | FAIL | 10/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,544 | final_text | - | 2.3s |
| `fixture-chat-correction-2` | 1 | PASS | 10/10 | claude-sonnet-5-5 | anthropic | - | 1 | 6,478 | final_text | - | 1.5s |
| `fixture-chat-correction-2` | 2 | PASS | 10/10 | claude-sonnet-5-5 | anthropic | - | 1 | 6,459 | final_text | - | 1.1s |
| `fixture-chat-correction-2` | 3 | PASS | 10/10 | claude-sonnet-5-5 | anthropic | - | 1 | 6,491 | final_text | - | 1.0s |
| `fixture-chat-correction-3` | 1 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,503 | final_text | - | 0.8s |
| `fixture-chat-correction-3` | 2 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,482 | final_text | - | 0.9s |
| `fixture-chat-correction-3` | 3 | FAIL | 10/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,527 | final_text | - | 0.9s |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,402 | final_text | - | 1.8s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,415 | final_text | - | 1.8s |
| `fixture-chat-revenue` | 3 | FAIL | 11/12 | claude-sonnet-5-5 | anthropic | - | 1 | 6,430 | final_text | - | 1.9s |
| `fixture-chat-private-vs-public` | 1 | PASS | 10/10 | claude-sonnet-5-5 | anthropic | - | 1 | 6,495 | final_text | - | 1.6s |
| `fixture-chat-private-vs-public` | 2 | PASS | 10/10 | claude-sonnet-5-5 | anthropic | - | 1 | 6,498 | final_text | - | 0.9s |
| `fixture-chat-private-vs-public` | 3 | PASS | 10/10 | claude-sonnet-5-5 | anthropic | - | 1 | 6,498 | final_text | - | 1.0s |
| `fixture-chat-public-filing` | 1 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | url_extract | 2 | 13,616 | final_text | - | 2.9s |
| `fixture-chat-public-filing` | 2 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | url_extract | 2 | 13,619 | final_text | - | 2.7s |
| `fixture-chat-public-filing` | 3 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | url_extract | 2 | 13,619 | final_text | - | 3.3s |
| `fixture-chat-confidential-filing` | 1 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | url_extract | 2 | 13,594 | final_text | - | 3.0s |
| `fixture-chat-confidential-filing` | 2 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | url_extract | 2 | 13,607 | final_text | - | 3.5s |
| `fixture-chat-confidential-filing` | 3 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | url_extract | 2 | 13,590 | final_text | - | 3.8s |
| `fixture-chat-downgrade` | 1 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,100 | final_text | - | 2.4s |
| `fixture-chat-downgrade` | 2 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,088 | final_text | - | 2.3s |
| `fixture-chat-downgrade` | 3 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,106 | final_text | - | 2.4s |
| `fixture-chat-no-catalyst` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,064 | final_text | - | 2.5s |
| `fixture-chat-no-catalyst` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,062 | final_text | - | 2.2s |
| `fixture-chat-no-catalyst` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote, web | 2 | 14,044 | final_text | - | 2.3s |
| `fixture-chat-dip-1` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,650 | final_text | - | 1.2s |
| `fixture-chat-dip-1` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,650 | final_text | - | 1.2s |
| `fixture-chat-dip-1` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,650 | final_text | - | 2.1s |
| `fixture-chat-dip-2` | 1 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | quote | 2 | 15,011 | final_text | - | 2.4s |
| `fixture-chat-dip-2` | 2 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | quote | 2 | 15,000 | final_text | - | 2.2s |
| `fixture-chat-dip-2` | 3 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | quote | 2 | 15,013 | final_text | - | 2.4s |
| `fixture-chat-bounce-1` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,650 | final_text | - | 1.3s |
| `fixture-chat-bounce-1` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,650 | final_text | - | 1.3s |
| `fixture-chat-bounce-1` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,650 | final_text | - | 1.3s |
| `fixture-chat-bounce-2` | 1 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | quote | 2 | 15,012 | final_text | - | 2.2s |
| `fixture-chat-bounce-2` | 2 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | quote | 2 | 15,011 | final_text | - | 2.2s |
| `fixture-chat-bounce-2` | 3 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | quote | 2 | 14,999 | final_text | - | 2.1s |
| `fixture-chat-bounce-3` | 1 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,962 | final_text | - | 1.1s |
| `fixture-chat-bounce-3` | 2 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,964 | final_text | - | 1.7s |
| `fixture-chat-bounce-3` | 3 | PASS | 11/11 | claude-sonnet-5-5 | anthropic | - | 1 | 6,948 | final_text | - | 1.2s |
| `fixture-chat-reporters` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,828 | final_text | - | 2.6s |
| `fixture-chat-reporters` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,815 | final_text | - | 2.4s |
| `fixture-chat-reporters` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,817 | final_text | - | 2.5s |
| `fixture-chat-gaps` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,552 | final_text | - | 1.6s |
| `fixture-chat-gaps` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,552 | final_text | - | 1.6s |
| `fixture-chat-gaps` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | market_report | 1 | 6,552 | final_text | - | 1.4s |
| `fixture-chat-intraday-1` | 1 | FAIL | 14/16 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 14,982 | final_text | - | 5.4s |
| `fixture-chat-intraday-1` | 2 | FAIL | 14/16 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 14,980 | final_text | - | 5.3s |
| `fixture-chat-intraday-1` | 3 | FAIL | 14/16 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 14,971 | final_text | - | 5.2s |
| `fixture-chat-intraday-2` | 1 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 15,314 | final_text | - | 4.9s |
| `fixture-chat-intraday-2` | 2 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | price_hist | 2 | 14,738 | final_text | - | 3.8s |
| `fixture-chat-intraday-2` | 3 | PASS | 14/14 | claude-sonnet-5-5 | anthropic | price_hist | 2 | 14,907 | final_text | - | 3.4s |
| `fixture-chat-cap-delta` | 1 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 14,811 | final_text | - | 4.6s |
| `fixture-chat-cap-delta` | 2 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 14,750 | final_text | - | 4.1s |
| `fixture-chat-cap-delta` | 3 | PASS | 16/16 | claude-sonnet-5-5 | anthropic | price_hist, quote | 2 | 14,743 | final_text | - | 4.0s |
| `fixture-chat-cap-threshold` | 1 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,229 | final_text | - | 3.8s |
| `fixture-chat-cap-threshold` | 2 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,229 | final_text | - | 4.0s |
| `fixture-chat-cap-threshold` | 3 | PASS | 13/13 | claude-sonnet-5-5 | anthropic | quote | 2 | 13,210 | final_text | - | 2.7s |
| `fixture-chat-rank-1` | 1 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 14,188 | final_text | - | 3.7s |
| `fixture-chat-rank-1` | 2 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 14,164 | final_text | - | 2.3s |
| `fixture-chat-rank-1` | 3 | PASS | 12/12 | claude-sonnet-5-5 | anthropic | quote | 2 | 14,167 | final_text | - | 3.8s |
| `fixture-chat-rank-2` | 1 | PASS | 9/9 | claude-sonnet-5-5 | anthropic | - | 1 | 6,509 | final_text | - | 0.7s |
| `fixture-chat-rank-2` | 2 | PASS | 9/9 | claude-sonnet-5-5 | anthropic | - | 1 | 6,466 | final_text | - | 1.4s |
| `fixture-chat-rank-2` | 3 | PASS | 9/9 | claude-sonnet-5-5 | anthropic | - | 1 | 6,482 | final_text | - | 1.3s |

## Failures and errors

- `fixture-chat-correction-1` attempt 1: answer:max_chars: answer length was 174; limit is 135
- `fixture-chat-correction-1` attempt 3: answer:max_chars: answer length was 206; limit is 135
- `fixture-chat-correction-3` attempt 3: answer:max_chars: answer length was 174; limit is 170
- `fixture-chat-revenue` attempt 3: answer:max_chars: answer length was 274; limit is 240
- `fixture-chat-intraday-1` attempt 1: answer:matches:1: required pattern '\\b(?:VRLN|Vireline)\\b(?=[^\\n]{0,85}\\b120\\b)(?=[^\\n]{0,85}\\b84\\b)[^\\n]{0,85}\\b30(?:\\.0+)?\\s*%' was missing; answer:matches:2: required pattern '\\b(?:QLNX|Quellin)\\b(?=[^\\n]{0,85}\\b80\\b)(?=[^\\n]{0,85}\\b72\\b)[^\\n]{0,85}\\b10(?:\\.0+)?\\s*%' was missing
- `fixture-chat-intraday-1` attempt 2: answer:matches:1: required pattern '\\b(?:VRLN|Vireline)\\b(?=[^\\n]{0,85}\\b120\\b)(?=[^\\n]{0,85}\\b84\\b)[^\\n]{0,85}\\b30(?:\\.0+)?\\s*%' was missing; answer:matches:2: required pattern '\\b(?:QLNX|Quellin)\\b(?=[^\\n]{0,85}\\b80\\b)(?=[^\\n]{0,85}\\b72\\b)[^\\n]{0,85}\\b10(?:\\.0+)?\\s*%' was missing
- `fixture-chat-intraday-1` attempt 3: answer:matches:1: required pattern '\\b(?:VRLN|Vireline)\\b(?=[^\\n]{0,85}\\b120\\b)(?=[^\\n]{0,85}\\b84\\b)[^\\n]{0,85}\\b30(?:\\.0+)?\\s*%' was missing; answer:matches:2: required pattern '\\b(?:QLNX|Quellin)\\b(?=[^\\n]{0,85}\\b80\\b)(?=[^\\n]{0,85}\\b72\\b)[^\\n]{0,85}\\b10(?:\\.0+)?\\s*%' was missing
