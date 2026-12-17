# Benchmark Results

Revision: `9a701f9 + working tree`
Captured: `2026-12-17T03:14:12.004643+00:00`
Execution: isolated Nycti agent loop with temporary SQLite; fixture cases use frozen tools and canaries use configured live providers.

# Nycti Live LLM Benchmark

- Batch: `c93a6af15e3b4af29c3b3bdf7c483c18`
- Manifest version: `36`
- Mode: `fixtures`
- Started: `2026-12-17T03:14:06.557785+00:00`
- Runtime: `5.4s`
- Pass rate: `6/6` (100.0%)
- Check score: `63/63` (100.0%)
- End-to-end latency: avg `899ms`, p50 `822ms`, p90 `1133ms`, max `1133ms`
- Agent averages: reply `899ms`, turns `1`, tools `0`, tokens `6457`

| Case | Attempt | Status | Score | Model | Provider | Tools called | Turns | Tokens | Stop reason | Log ID | Runtime |
| --- | ---: | --- | ---: | --- | --- | --- | ---: | ---: | --- | ---: | ---: |
| `fixture-style-brief` | 1 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,398 | final_text | - | 0.8s |
| `fixture-style-brief` | 2 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,406 | final_text | - | 0.6s |
| `fixture-style-brief` | 3 | PASS | 9/9 | claude-fable-5-2 | anthropic | - | 1 | 6,397 | final_text | - | 0.6s |
| `fixture-style-depth` | 1 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,513 | final_text | - | 1.1s |
| `fixture-style-depth` | 2 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,519 | final_text | - | 1.1s |
| `fixture-style-depth` | 3 | PASS | 12/12 | claude-fable-5-2 | anthropic | - | 1 | 6,508 | final_text | - | 1.1s |
