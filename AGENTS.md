# Working on Nycti

Nycti is a low-cost Discord assistant for a private friend server. Work proactively
within the requested scope. For advice or alternatives, investigate and recommend
first. Ask before material changes in direction.

## Workflow

- Use the existing shared checkout on `main` unless the user asks otherwise.
  Give parallel workers disjoint file ownership. Inspect existing changes first;
  never overwrite another contributor's work or create a branch per component.
- Read [README](README.md), [bot.py](src/nycti/bot.py), then the relevant module
  and tests. [Architecture](docs/architecture.md) describes the agent, tool
  contracts and shared runtime. Python 3.11+, discord.py, async SQLAlchemy.
- Give each behavior one authoritative implementation. Keep permission and safety
  checks independent of model output. Prefer composable services to large Discord
  handlers. Avoid unnecessary dependencies and gratuitous compatibility layers.
- Keep the CLI, `/benchmark` and `src/nycti_benchmarks` working. Archive results and
  raw traces under `benchmarks/results/`, never in the root. No real identities,
  production messages, credentials or private incident files in fixtures or Git.
- Add regression tests for behavior changes. With `.[dev]` installed, run
  `python scripts/check_ci.py` before committing. Live benchmarks, including
  fixture mode, require an approved API budget.
- Update `src/nycti/changelog.md` with cumulative dated entries for user-facing
  changes, operations, fixes and refactors. Update tests and docs with any renamed
  command, model, setting or table. Never commit `.env` or secrets.

## Product boundaries

- Use mentions and replies by default. Leading-name invocation is opt-in.
  Never send every message to a model.
- Prefer a short bounded reply chain and recent channel window. Read same-guild
  linked messages only after checking requester access to the channel/thread.
  Bound images, label their source, and include current attachments. Use the
  configured vision prepass when applicable; keep the tool loop on the chat route.
- Let the model choose among available reads. Prefer Tavily Extract for supplied
  URLs and direct embeddable image URLs for visual examples. Respect Discord limits.
- Use `market_report` for complete price reports, `quote` and research for analysis,
  and `watchlist` for explicit personal edits. Require memory opt-in and a committed
  receipt. Never infer another owner or infer a successful change from model text.
- Cross-channel sends must be explicit and in-guild. External actions require
  exact server-validated `/confirm` proposals. Reminders are persisted and polled.
- The only automatic guild-write exception is the authorized emoji pool: configured
  guild only, at most 20 slots, two public uses, image safety, verified bot ownership
  before rotation and pin/block controls. Never delete manual or pre-existing emoji.
  Meaning learning needs bounded context and local plus model safety checks.
  Authorized seven-day public history/reaction backfills retain only emoji metadata,
  count floors and deduplication hashes, never message text. Import safeguards apply.

## Data, memory and cost

- Keep DB sessions short. Use one SQLite replica on a persistent volume;
  no automatic backup worker. See [storage](docs/sqlite.md) for manual recovery.
  Make schema changes backward-compatible and record them in the existing migration
  ledger in `db/session.py` after table creation. No second migration runner.
- Memory is selective and opt-in. Never save secrets, sensitive data or raw history.
  Require local filtering, model judgment, category and confidence checks and dedupe.
  Favor durable preferences, plans, projects and shared lore over one-off jokes.
  Require author evidence per fact. Keep raw excerpts out of new rows. Respect
  ownership, visibility, expiry and corrections. Test multi-user memory changes.
- When embeddings are configured, use hybrid retrieval and embed writes when
  possible. Keep `/show memory:true` independent of latency debug.
- Optional procedures may retain methods only, never prompts, answers, tool values,
  identities or run-specific facts. Execution alone cannot promote them. Require
  explicit validation for retrieval and demote on direct negative feedback.
- Track usage/cost per LLM call. Use cheaper background models and small context
  windows. Validate settings in `config.py` and document new variables in
  `.env.example` and `README.md`. Keep search and embeddings optional. Configure
  model fallback chains rather than hardcoding rescue models.

Call out any proposed weakening of these boundaries explicitly.
