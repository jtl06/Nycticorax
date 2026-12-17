# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:39:13.818966+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `ba8a6d06385c40dfbaf6b3b811bf2096`
- Manifest version: `37`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:36:54.716043+00:00`
- Runtime: `139.0s`
- Pass rate: `39/39` (100.0%)
- Check score: `513/513` (100.0%)
- End-to-end latency: avg `1229ms`, p50 `1188ms`, p90 `2138ms`, max `2999ms`
- Agent averages: reply `1218ms`, turns `1.54`, tools `1.08`, tokens `10901`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-dip-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 1.1s |
| `fixture-chat-dip-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 0.8s |
| `fixture-chat-dip-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 0.8s |
| `fixture-chat-dip-2` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,934 | final_text | - | 1.3s |
| `fixture-chat-dip-2` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,913 | final_text | - | 1.2s |
| `fixture-chat-dip-2` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,924 | final_text | - | 1.3s |
| `fixture-chat-bounce-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 0.9s |
| `fixture-chat-bounce-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 0.9s |
| `fixture-chat-bounce-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,648 | final_text | - | 0.8s |
| `fixture-chat-bounce-2` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,943 | final_text | - | 1.3s |
| `fixture-chat-bounce-2` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,934 | final_text | - | 1.5s |
| `fixture-chat-bounce-2` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | quote | 2 | 14,943 | final_text | - | 1.4s |
| `fixture-chat-bounce-3` | 1 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,966 | final_text | - | 0.6s |
| `fixture-chat-bounce-3` | 2 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,962 | final_text | - | 0.6s |
| `fixture-chat-bounce-3` | 3 | PASS | 11/11 | claude-fable-5-2 | anthropic | - | 1 | 6,960 | final_text | - | 0.5s |
| `fixture-chat-reporters` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,711 | final_text | - | 0.9s |
| `fixture-chat-reporters` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,711 | final_text | - | 0.9s |
| `fixture-chat-reporters` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,711 | final_text | - | 0.8s |
| `fixture-chat-gaps` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,538 | final_text | - | 0.7s |
| `fixture-chat-gaps` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,538 | final_text | - | 0.7s |
| `fixture-chat-gaps` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | market_report | 1 | 6,538 | final_text | - | 0.9s |
| `fixture-chat-intraday-1` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,654 | final_text | - | 2.1s |
| `fixture-chat-intraday-1` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,619 | final_text | - | 2.0s |
| `fixture-chat-intraday-1` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,990 | final_text | - | 3.0s |
| `fixture-chat-intraday-2` | 1 | PASS | 14/14 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 15,120 | final_text | - | 1.7s |
| `fixture-chat-intraday-2` | 2 | PASS | 14/14 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 15,118 | final_text | - | 1.6s |
| `fixture-chat-intraday-2` | 3 | PASS | 14/14 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 15,207 | final_text | - | 1.6s |
| `fixture-chat-cap-delta` | 1 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,658 | final_text | - | 2.1s |
| `fixture-chat-cap-delta` | 2 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,675 | final_text | - | 2.2s |
| `fixture-chat-cap-delta` | 3 | PASS | 16/16 | claude-fable-5-2 | anthropic | price_hist, quote | 2 | 14,688 | final_text | - | 2.5s |
| `fixture-chat-cap-threshold` | 1 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,137 | final_text | - | 1.2s |
| `fixture-chat-cap-threshold` | 2 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,130 | final_text | - | 1.2s |
| `fixture-chat-cap-threshold` | 3 | PASS | 13/13 | claude-fable-5-2 | anthropic | quote | 2 | 13,130 | final_text | - | 1.1s |
| `fixture-chat-rank-1` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 14,168 | final_text | - | 1.3s |
| `fixture-chat-rank-1` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 14,168 | final_text | - | 1.3s |
| `fixture-chat-rank-1` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | quote | 2 | 14,168 | final_text | - | 1.2s |
| `fixture-chat-rank-2` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,467 | final_text | - | 0.4s |
| `fixture-chat-rank-2` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,467 | final_text | - | 0.6s |
| `fixture-chat-rank-2` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,478 | final_text | - | 0.5s |
