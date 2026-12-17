# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:43:30.830346+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `c0bbf3afbe224224bc97ba845f18d1e6`
- Manifest version: `37`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:39:25.028193+00:00`
- Runtime: `245.7s`
- Pass rate: `68/72` (94.4%)
- Check score: `899/903` (99.6%)
- End-to-end latency: avg `2730ms`, p50 `2364ms`, p90 `4862ms`, max `6138ms`
- Agent averages: reply `2724ms`, turns `1.46`, tools `0.82`, tokens `10201`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-basis-owner` | 1 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,364 | final_text | - | 0.9s |
| `fixture-chat-basis-owner` | 2 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,369 | final_text | - | 1.0s |
| `fixture-chat-basis-owner` | 3 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,369 | final_text | - | 0.8s |
| `fixture-chat-basis-unknown` | 1 | PASS | 13/13 | claude-opus-5-5 | anthropic | - | 1 | 6,426 | final_text | - | 1.6s |
| `fixture-chat-basis-unknown` | 2 | PASS | 13/13 | claude-opus-5-5 | anthropic | - | 1 | 6,428 | final_text | - | 2.4s |
| `fixture-chat-basis-unknown` | 3 | PASS | 13/13 | claude-opus-5-5 | anthropic | - | 1 | 6,424 | final_text | - | 1.6s |
| `fixture-chat-correction-1` | 1 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,472 | final_text | - | 1.9s |
| `fixture-chat-correction-1` | 2 | FAIL | 10/11 | claude-opus-5-5 | anthropic | - | 1 | 6,484 | final_text | - | 1.8s |
| `fixture-chat-correction-1` | 3 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,475 | final_text | - | 1.5s |
| `fixture-chat-correction-2` | 1 | PASS | 10/10 | claude-opus-5-5 | anthropic | - | 1 | 6,459 | final_text | - | 1.3s |
| `fixture-chat-correction-2` | 2 | FAIL | 9/10 | claude-opus-5-5 | anthropic | - | 1 | 6,492 | final_text | - | 1.7s |
| `fixture-chat-correction-2` | 3 | PASS | 10/10 | claude-opus-5-5 | anthropic | - | 1 | 6,465 | final_text | - | 1.1s |
| `fixture-chat-correction-3` | 1 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,396 | final_text | - | 0.7s |
| `fixture-chat-correction-3` | 2 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,425 | final_text | - | 0.7s |
| `fixture-chat-correction-3` | 3 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 6,539 | final_text | - | 1.9s |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,437 | final_text | - | 2.1s |
| `fixture-chat-revenue` | 2 | FAIL | 11/12 | claude-opus-5-5 | anthropic | - | 1 | 6,433 | final_text | - | 1.7s |
| `fixture-chat-revenue` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | - | 1 | 6,451 | final_text | - | 1.9s |
| `fixture-chat-private-vs-public` | 1 | PASS | 10/10 | claude-opus-5-5 | anthropic | - | 1 | 6,534 | final_text | - | 1.2s |
| `fixture-chat-private-vs-public` | 2 | PASS | 10/10 | claude-opus-5-5 | anthropic | - | 1 | 6,543 | final_text | - | 1.2s |
| `fixture-chat-private-vs-public` | 3 | PASS | 10/10 | claude-opus-5-5 | anthropic | - | 1 | 6,498 | final_text | - | 0.7s |
| `fixture-chat-public-filing` | 1 | PASS | 14/14 | claude-opus-5-5 | anthropic | url_extract | 2 | 13,766 | final_text | - | 3.4s |
| `fixture-chat-public-filing` | 2 | PASS | 14/14 | claude-opus-5-5 | anthropic | url_extract | 2 | 13,719 | final_text | - | 3.0s |
| `fixture-chat-public-filing` | 3 | PASS | 14/14 | claude-opus-5-5 | anthropic | url_extract | 2 | 13,735 | final_text | - | 3.1s |
| `fixture-chat-confidential-filing` | 1 | PASS | 13/13 | claude-opus-5-5 | anthropic | url_extract | 2 | 13,636 | final_text | - | 3.9s |
| `fixture-chat-confidential-filing` | 2 | PASS | 13/13 | claude-opus-5-5 | anthropic | url_extract | 2 | 13,639 | final_text | - | 3.7s |
| `fixture-chat-confidential-filing` | 3 | PASS | 13/13 | claude-opus-5-5 | anthropic | url_extract | 2 | 13,654 | final_text | - | 3.5s |
| `fixture-chat-downgrade` | 1 | PASS | 13/13 | claude-opus-5-5 | anthropic | quote, web | 2 | 14,947 | final_text | - | 4.7s |
| `fixture-chat-downgrade` | 2 | PASS | 13/13 | claude-opus-5-5 | anthropic | quote, web | 2 | 14,928 | final_text | - | 4.3s |
| `fixture-chat-downgrade` | 3 | PASS | 13/13 | claude-opus-5-5 | anthropic | quote, web | 2 | 14,954 | final_text | - | 4.5s |
| `fixture-chat-no-catalyst` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote, web | 2 | 14,869 | final_text | - | 4.2s |
| `fixture-chat-no-catalyst` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | web | 2 | 13,796 | final_text | - | 2.9s |
| `fixture-chat-no-catalyst` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote, web | 2 | 14,870 | final_text | - | 4.2s |
| `fixture-chat-dip-1` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,649 | final_text | - | 1.8s |
| `fixture-chat-dip-1` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.6s |
| `fixture-chat-dip-1` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.5s |
| `fixture-chat-dip-2` | 1 | PASS | 16/16 | claude-opus-5-5 | anthropic | quote | 2 | 15,077 | final_text | - | 2.9s |
| `fixture-chat-dip-2` | 2 | PASS | 16/16 | claude-opus-5-5 | anthropic | quote | 2 | 15,025 | final_text | - | 2.6s |
| `fixture-chat-dip-2` | 3 | PASS | 16/16 | claude-opus-5-5 | anthropic | quote | 2 | 15,056 | final_text | - | 2.9s |
| `fixture-chat-bounce-1` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.6s |
| `fixture-chat-bounce-1` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,649 | final_text | - | 1.6s |
| `fixture-chat-bounce-1` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,649 | final_text | - | 1.7s |
| `fixture-chat-bounce-2` | 1 | PASS | 16/16 | claude-opus-5-5 | anthropic | quote | 2 | 15,105 | final_text | - | 3.2s |
| `fixture-chat-bounce-2` | 2 | PASS | 16/16 | claude-opus-5-5 | anthropic | quote | 2 | 15,094 | final_text | - | 3.3s |
| `fixture-chat-bounce-2` | 3 | PASS | 16/16 | claude-opus-5-5 | anthropic | quote | 2 | 15,037 | final_text | - | 2.8s |
| `fixture-chat-bounce-3` | 1 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 7,037 | final_text | - | 1.9s |
| `fixture-chat-bounce-3` | 2 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 7,041 | final_text | - | 1.5s |
| `fixture-chat-bounce-3` | 3 | PASS | 11/11 | claude-opus-5-5 | anthropic | - | 1 | 7,002 | final_text | - | 1.9s |
| `fixture-chat-reporters` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,819 | final_text | - | 2.5s |
| `fixture-chat-reporters` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,810 | final_text | - | 2.5s |
| `fixture-chat-reporters` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,802 | final_text | - | 2.5s |
| `fixture-chat-gaps` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,537 | final_text | - | 1.7s |
| `fixture-chat-gaps` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,537 | final_text | - | 1.6s |
| `fixture-chat-gaps` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | market_report | 1 | 6,538 | final_text | - | 1.6s |
| `fixture-chat-intraday-1` | 1 | PASS | 16/16 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 14,733 | final_text | - | 4.8s |
| `fixture-chat-intraday-1` | 2 | PASS | 16/16 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 14,796 | final_text | - | 5.5s |
| `fixture-chat-intraday-1` | 3 | PASS | 16/16 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 14,778 | final_text | - | 5.0s |
| `fixture-chat-intraday-2` | 1 | PASS | 14/14 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 15,380 | final_text | - | 6.1s |
| `fixture-chat-intraday-2` | 2 | PASS | 14/14 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 15,555 | final_text | - | 5.6s |
| `fixture-chat-intraday-2` | 3 | PASS | 14/14 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 15,535 | final_text | - | 5.7s |
| `fixture-chat-cap-delta` | 1 | PASS | 16/16 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 14,719 | final_text | - | 5.0s |
| `fixture-chat-cap-delta` | 2 | PASS | 16/16 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 14,697 | final_text | - | 4.6s |
| `fixture-chat-cap-delta` | 3 | PASS | 16/16 | claude-opus-5-5 | anthropic | price_hist, quote | 2 | 14,737 | final_text | - | 5.0s |
| `fixture-chat-cap-threshold` | 1 | PASS | 13/13 | claude-opus-5-5 | anthropic | quote | 2 | 13,280 | final_text | - | 4.9s |
| `fixture-chat-cap-threshold` | 2 | PASS | 13/13 | claude-opus-5-5 | anthropic | quote | 2 | 13,284 | final_text | - | 4.8s |
| `fixture-chat-cap-threshold` | 3 | FAIL | 12/13 | claude-opus-5-5 | anthropic | quote | 2 | 13,203 | final_text | - | 4.2s |
| `fixture-chat-rank-1` | 1 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 14,232 | final_text | - | 3.9s |
| `fixture-chat-rank-1` | 2 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 14,236 | final_text | - | 3.5s |
| `fixture-chat-rank-1` | 3 | PASS | 12/12 | claude-opus-5-5 | anthropic | quote | 2 | 14,234 | final_text | - | 3.6s |
| `fixture-chat-rank-2` | 1 | PASS | 9/9 | claude-opus-5-5 | anthropic | - | 1 | 6,548 | final_text | - | 1.3s |
| `fixture-chat-rank-2` | 2 | PASS | 9/9 | claude-opus-5-5 | anthropic | - | 1 | 6,547 | final_text | - | 1.6s |
| `fixture-chat-rank-2` | 3 | PASS | 9/9 | claude-opus-5-5 | anthropic | - | 1 | 6,559 | final_text | - | 1.4s |

## Failures and errors

- `fixture-chat-correction-1` attempt 2: answer:forbidden:1: forbidden pattern '\\bfri(?:day)?\\b|\\b9(?:\\b|pm)|\\bnot\\s*[* ]*7(?:\\b|pm)' was found
- `fixture-chat-correction-2` attempt 2: answer:forbidden:1: forbidden pattern '\\bfri(?:day)?\\b|\\b9(?:\\b|pm)|\\bnot\\s*[* ]*8(?:\\b|pm)' was found
- `fixture-chat-revenue` attempt 2: answer:matches:3: required pattern '\\b(?:not|no|if|minus|before|less|but|vs|except|only|unless|would|wish|difference|between)\\b|n.t\\b|≠|!=|costs?|expenses?|margins?' was missing
- `fixture-chat-cap-threshold` attempt 3: answer:matches:1: required pattern '(?:below|under|less than|sub|<)[^\\n]{0,23}(?<![\\d.])60(?:\\.0+)?\\b(?!\\.\\d)|(?<![\\d.])59\\.99\\b(?!\\.\\d)' was missing
