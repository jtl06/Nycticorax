# How a request runs

Nycti has one Python application and a separate evaluation package in the same
repository. The Discord adapter, command-line smoke run and benchmarks call
`Agent.respond`. Live requests use `AgentRequest`. A [ReplayRequest](../src/nycti/replay.py)
accepts only synthetic context and cannot borrow a caller's identity or personal data.

## Ownership

1. [Runtime](../src/nycti/runtime.py) owns the database and provider connections.
   `build_application` connects shared services to the agent. `isolated_agent` uses
   temporary SQLite and no Discord client; it can still make paid provider calls.
2. [Discord](../src/nycti/discord/message_pipeline.py) gates invocations, checks
   visibility, collects a bounded history and delivers the answer. Only this layer
   knows about Discord interactions, progress edits and message IDs for delivery.
   An active channel/member slot accepts up to three new invocations as text
   updates. The loop checks at model and read boundaries, drops superseded
   drafts and receipts, and retains evidence, usage and limits. It seals the
   slot before dispatching writes. Other messages never enter the slot.
3. [Agent](../src/nycti/agent.py) prepares context and images, then hands a
   `Conversation` to the [orchestrator](../src/nycti/chat/orchestrator.py).
   [RequestScope](../src/nycti/chat/tool_io.py) carries the caller identity and
   write receipts. It also carries the IDs actually shown in recent context.
   `channel_ctx` excludes those IDs, not a page offset. A targeted speaker or topic
   search can revisit clipped previews and returns at most ten attributed excerpts
   without a separate summary call.
   [Execution planning](../src/nycti/chat/execution_plan.py) intersects the profile,
   configured tools and any caller restrictions before the first model turn.
   The model interprets ordinary conversation. Only explicit command syntax and
   concrete inputs like URLs affect routing. Validate tool arguments, access,
   budgets and outcomes, not the user's words. Add phrasing regressions to
   the simulator instead of adding keyword lists to the runtime.
   `ExecutionPlan.initial_messages` and the [prompt builders](../src/nycti/prompts.py)
   also generate the local example. Put stable tool guidance on its schema, not in another prompt.
4. A per-request `AgentRun` holds the deadline, budget, conversation and evidence.
   The [batch plan](../src/nycti/chat/tool_plan.py) separates disallowed and
   duplicate calls from budget skips without changing the conversation.
   [ToolSession](../src/nycti/chat/tool_flow.py) records skips and charges only
   scheduled attempts before dispatch. Only a unique matching receipt proves success. A failed read
   marked retryable may be requested once more. A single-use tool can receive
   one corrected input after a preflight rejection. An attempted write cannot be replayed.
   [ToolRunner](../src/nycti/chat/tool_runner.py) overlaps independent work. A report
   waits for watchlist edits; a failed edit must not silently quote the old list.
   A complete report and its save receipt can finish together without a second model turn.
5. [AgentReply](../src/nycti/chat/contracts.py) separates the model answer from
   server receipts. Discord renders charts from [typed reports](../src/nycti/market_reports.py);
   text clients and rendering failures use the same values. The agent schedules learning
   only after complete delivery. [Feedback](../src/nycti/feedback.py) binds delivered
   messages to scoped snapshots for buttons, corrections and reports. Only the model
   projection groups rows by columns. Refresh compares the selected price with
   the clicked receipt for the same symbol, currency and session, then binds a new
   snapshot without copying the previous member's prompt. Why and Expand run
   privately, without memories or writes. My Stocks is a separate private read:
   it uses only the clicker's active watchlist, never a saved original prompt or
   the chart's comparison data. The button does not call a model.
6. A [run record](../src/nycti/agent_trace.py) freezes counters, steps and model
   usage before background logging. The writer never queues prompts or tool results.
   [Usage reports](../src/nycti/usage.py) serve both Discord and diagnostics.
   Never use diagnostics as permission to act.
   [Undo](../src/nycti/memory/undo.py) lives only in the issuing view and
   matches the owner, guild, channel, opt-in and settings version in the
   update. Reused, expired or stale clicks cannot restore a previous note.

## Latency safeguards

- Only price reports can finish early on a current, complete Yahoo print. Both
  feeds still participate in quote research. Cancelling an async wait does not
  undo an HTTP request. Twelve Data keeps its slot until the in-flight thread
  finishes so a late quota error still pauses subsequent quotes and history.
- Performance and drawdown charts keep each ticker's prices on one history
  series. Lagging primary rows get up to two seconds within the batch deadline
  for a newer complete series. When coverage differs, the chart labels row dates.
- Web reads share matching queries and filters for one request. A fully repeated
  batch pauses web for one model turn outside deep mode. Other tools remain eligible.
- Older chat reads have an eight-second limit. Short summaries go to the caller
  directly; longer ones allow three seconds for reduction before falling back to
  a labeled excerpt. Only recovery after provider error has a 15-second ceiling,
  always inside the existing request deadline.

## Add a tool

For a small example, follow `web_search` from [its handler](../src/nycti/chat/tools/content.py)
to [the registry](../src/nycti/chat/tools/registry.py).

1. Declare a typed `ToolInput` with `argument(...)` fields. Schema generation and
   local parsing share it. Normalize domain-specific inputs here, not in the prompt.
2. Write an async `(runtime, payload, context)` handler with the concrete payload
   annotation. Append nested model usage to `context.usage_records` immediately,
   even if the tool can time out later. Return `ToolExecutionResult`. Separate data from formatting;
   see [market history](../src/nycti/market_history.py) and [the adapter](../src/nycti/chat/tools/history.py).
3. Add a `ToolSpec` to the handler module's `TOOLS` tuple. Declare availability,
   evidence visibility (private by default), timing, cost and timeout. `invoke` checks
   availability and input before dispatch. Use `once_per_run` for single-use tools.
   Wire clients in `runtime.py`. Independent tools run together. Set `strict_json = True`
   for writes. Use `Schedule.SETTINGS` and [scope.writes.commit](../src/nycti/chat/tool_io.py)
   for personal edits, `Schedule.AFTER_SETTINGS` for dependent reads. External actions
   still need [server-validated confirmation](../src/nycti/chat/action_confirmation.py).
4. `content` is model evidence, never a fallback. Set `fallback_reply` only for text
   safe to show if synthesis fails. Use `receipt` for an authoritative confirmation or
   market report, and `terminal=True` only if it answers the entire request.
   Quote coverage comes from per-symbol results, never by parsing prose or counters.
5. Follow the [single-registration test](../tests/test_chat_orchestrator.py) for
   offline success, invalid input and permissions. Test partial failure and add a
   synthetic [replay](../benchmarks/README.md) for multi-turn behavior. Don't put
   the expected answer or a forced tool sequence in a replay prompt.

## Other extension points

- **Settings and storage:** Declare parsing, limits and aliases with the field in
  [Settings](../src/nycti/config.py). Record schema upgrades in the existing
  [migration ledger](../src/nycti/db/session.py); adding a model column alone
  does not migrate an existing SQLite file.
- **Providers:** [endpoint](../src/nycti/llm/endpoint.py) owns one transport and
  provider attempts. [Client](../src/nycti/llm/client.py) owns quota and fallback
  across endpoints. Depend on `ChatModel` for tool turns, [TextModel](../src/nycti/llm/types.py)
  for summaries and `MemoryModel` for recall. Inject a fake transport in offline tests.
- **Emoji:** [live learning](../src/nycti/emoji_learning.py) and history backfill
  share the [catalog](../src/nycti/emoji_catalog.py) and [import policy](../src/nycti/discord/emoji_pool.py).
  Recheck controls under the catalog lock before rotating a managed slot.
- **Memory:** [extraction](../src/nycti/memory/extractor.py) checks each fact against
  the current author's words in one background call. Only bounded attribute names,
  not stored values, help it reuse keys. [Writes](../src/nycti/memory/service.py)
  recheck opt-in and apply corrections to the contributor's own rows. Prompt and
  tool recall share [ranking](../src/nycti/memory/retriever.py) over
  [visible rows](../src/nycti/memory/queries.py). [Preferences](../src/nycti/memory/profile.py)
  bind each settings snapshot to its owner. The model resolves profile edits
  from the conversation. The tool receives the caller's saved note and a
  typed edit, not the original request or history. A patch must target unique,
  non-overlapping text in the saved note, not a quotation in the request.
  The write checks opt-in and the original note atomically. Only the caller's
  compact note changes; the turn isn't passed to background memory learning.
  The compact user and server views fill in other current facts. Specific server
  conventions use the latest visible confirmation, without rewriting other owners.
  Background extraction uses the model's typed judgments with verbatim author
  evidence. Only a public channel can supply new shared facts. Ordinary recall
  uses the configured retrieval limit; only `memory_search(include_history=true)`
  can request closed facts from chat. Expired notes stay hidden.
- **Procedures:** opt-in [learning](../src/nycti/procedures/policy.py) accepts
  abstract methods only. Successful delivery alone never promotes a candidate.
  [Personal methods](../src/nycti/procedures/skills.py) share the table but
  have an owner settings ID. They are excluded from guild retrieval, caches
  and reinforcement. Only names go into context; `skill` loads a confirmed
  method or proposes an exact replacement/deletion. Replacement gets a new
  ID so delayed feedback cannot pause a newer method.
- **Page alerts:** [page_watches](../src/nycti/page_watches.py) establishes a
  baseline at confirmation and stores only the public target, condition,
  hashes and scheduling metadata. Polls share source reads. A tool-free,
  metered background call can select a new passage, never compose a ping.
  Check channel access again and consume the row before sending. Delivery
  favors avoiding a duplicate ping over retrying an ambiguous Discord error.
- **Evaluation:** [nycti_benchmarks](../src/nycti_benchmarks/) owns fixtures,
  scenarios, scoring and reports. Runtime metrics must not import the evaluator.
