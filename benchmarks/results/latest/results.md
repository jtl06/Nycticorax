# Benchmark Results

[Fable 5.2 Low: Standard vs Fast](../2026-12-17-fable-speed/results.md) |
[Raw Standard traces](traces.md)

This run used the original Fast prompt from `c855287` and an isolated Standard
profile. The live Discord bot remains on Fast.

Revision: `a0358c8`
Captured: `2026-12-17T08:55:10.227552+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `601cc41d75184658bab1afd2459d33fd`
- Manifest version: `39`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T08:51:04.064538+00:00`
- Runtime: `246.1s`
- Pass rate: `72/72` (100.0%)
- Check score: `912/912` (100.0%)
- End-to-end latency: avg `2275ms`, p50 `1782ms`, p90 `3924ms`, max `7675ms`
- Agent averages: reply `2269ms`, turns `1.46`, tools `0.83`, tokens `10137`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-basis-owner` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,369 | final_text | - | 1.2s |
| `fixture-chat-basis-owner` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,369 | final_text | - | 1.1s |
| `fixture-chat-basis-owner` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,369 | final_text | - | 0.8s |
| `fixture-chat-basis-unknown` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,383 | final_text | - | 0.9s |
| `fixture-chat-basis-unknown` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,384 | final_text | - | 1.3s |
| `fixture-chat-basis-unknown` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | - | 1 | 6,383 | final_text | - | 1.0s |
| `fixture-chat-correction-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,386 | final_text | - | 1.1s |
| `fixture-chat-correction-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,386 | final_text | - | 0.8s |
| `fixture-chat-correction-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,386 | final_text | - | 1.0s |
| `fixture-chat-correction-2` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,395 | final_text | - | 0.7s |
| `fixture-chat-correction-2` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,395 | final_text | - | 0.6s |
| `fixture-chat-correction-2` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,395 | final_text | - | 0.8s |
| `fixture-chat-correction-3` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,385 | final_text | - | 0.9s |
| `fixture-chat-correction-3` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,385 | final_text | - | 0.6s |
| `fixture-chat-correction-3` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,385 | final_text | - | 0.9s |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,371 | final_text | - | 1.2s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,377 | final_text | - | 1.3s |
| `fixture-chat-revenue` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,382 | final_text | - | 1.3s |
| `fixture-chat-private-vs-public` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,498 | final_text | - | 0.7s |
| `fixture-chat-private-vs-public` | 2 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,498 | final_text | - | 0.7s |
| `fixture-chat-private-vs-public` | 3 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,495 | final_text | - | 0.7s |
| `fixture-chat-public-filing` | 1 | PASS | 14/14 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,610 | final_text | - | 3.8s |
| `fixture-chat-public-filing` | 2 | PASS | 14/14 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,610 | final_text | - | 3.2s |
| `fixture-chat-public-filing` | 3 | PASS | 14/14 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,606 | final_text | - | 3.5s |
| `fixture-chat-confidential-filing` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,567 | final_text | - | 3.3s |
| `fixture-chat-confidential-filing` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,544 | final_text | - | 3.3s |
| `fixture-chat-confidential-filing` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | url_extract | 2 | 13,540 | final_text | - | 3.2s |
| `fixture-chat-downgrade` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,803 | final_text | - | 3.1s |
| `fixture-chat-downgrade` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,791 | final_text | - | 3.2s |
| `fixture-chat-downgrade` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,788 | final_text | - | 3.6s |
| `fixture-chat-no-catalyst` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,624 | final_text | - | 3.0s |
| `fixture-chat-no-catalyst` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,629 | final_text | - | 3.9s |
| `fixture-chat-no-catalyst` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote, web | 2 | 14,631 | final_text | - | 3.7s |
| `fixture-chat-dip-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.8s |
| `fixture-chat-dip-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.6s |
| `fixture-chat-dip-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.8s |
| `fixture-chat-dip-2` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,924 | final_text | - | 2.8s |
| `fixture-chat-dip-2` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,925 | final_text | - | 2.4s |
| `fixture-chat-dip-2` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,925 | final_text | - | 2.3s |
| `fixture-chat-bounce-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.7s |
| `fixture-chat-bounce-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.8s |
| `fixture-chat-bounce-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.6s |
| `fixture-chat-bounce-2` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,948 | final_text | - | 2.5s |
| `fixture-chat-bounce-2` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,951 | final_text | - | 2.5s |
| `fixture-chat-bounce-2` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,946 | final_text | - | 2.3s |
| `fixture-chat-bounce-3` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,959 | final_text | - | 1.1s |
| `fixture-chat-bounce-3` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,981 | final_text | - | 1.2s |
| `fixture-chat-bounce-3` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,973 | final_text | - | 1.4s |
| `fixture-chat-reporters` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,711 | final_text | - | 1.9s |
| `fixture-chat-reporters` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,711 | final_text | - | 1.7s |
| `fixture-chat-reporters` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,711 | final_text | - | 1.9s |
| `fixture-chat-gaps` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,538 | final_text | - | 1.6s |
| `fixture-chat-gaps` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,538 | final_text | - | 1.7s |
| `fixture-chat-gaps` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,538 | final_text | - | 1.7s |
| `fixture-chat-intraday-1` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,680 | final_text | - | 5.0s |
| `fixture-chat-intraday-1` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,911 | final_text | - | 7.7s |
| `fixture-chat-intraday-1` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,802 | final_text | - | 6.1s |
| `fixture-chat-intraday-2` | 1 | PASS | 14/14 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 15,157 | final_text | - | 4.1s |
| `fixture-chat-intraday-2` | 2 | PASS | 14/14 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 15,221 | final_text | - | 3.7s |
| `fixture-chat-intraday-2` | 3 | PASS | 14/14 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 15,209 | final_text | - | 3.9s |
| `fixture-chat-cap-delta` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,678 | final_text | - | 5.6s |
| `fixture-chat-cap-delta` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,694 | final_text | - | 5.6s |
| `fixture-chat-cap-delta` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,651 | final_text | - | 5.1s |
| `fixture-chat-cap-threshold` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,198 | final_text | - | 2.9s |
| `fixture-chat-cap-threshold` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,138 | final_text | - | 2.1s |
| `fixture-chat-cap-threshold` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,174 | final_text | - | 2.6s |
| `fixture-chat-rank-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 14,192 | final_text | - | 2.3s |
| `fixture-chat-rank-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 14,192 | final_text | - | 2.3s |
| `fixture-chat-rank-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 14,192 | final_text | - | 2.4s |
| `fixture-chat-rank-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,500 | final_text | - | 0.9s |
| `fixture-chat-rank-2` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,491 | final_text | - | 1.0s |
| `fixture-chat-rank-2` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,491 | final_text | - | 0.7s |
