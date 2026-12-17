# Benchmark Results

Revision: `c855287 + working tree`
Captured: `2026-12-17T07:57:26.162705+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `cbd00896bcb943bb837cd17bbdb3067c`
- Manifest version: `39`
- Mode: `fixtures`
- Evidence: `internal`
- Started: `2026-12-17T07:57:13.346743+00:00`
- Runtime: `12.8s`
- Pass rate: `6/6` (100.0%)
- Check score: `66/66` (100.0%)
- End-to-end latency: avg `634ms`, p50 `647ms`, p90 `832ms`, max `832ms`
- Agent averages: reply `633ms`, turns `1`, tools `0`, tokens `6428`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-chat-revenue` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,492 | final_text | - | 0.8s |
| `fixture-chat-revenue` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,503 | final_text | - | 0.6s |
| `fixture-chat-revenue` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,502 | final_text | - | 0.7s |
| `fixture-banter-depth-1` | 1 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,357 | final_text | - | 0.5s |
| `fixture-banter-depth-1` | 2 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,357 | final_text | - | 0.7s |
| `fixture-banter-depth-1` | 3 | PASS | 10/10 | claude-fable-5-2 | anthropic | - | 1 | 6,356 | final_text | - | 0.5s |
