"""Keep ordinary context reads in one transaction; never hold it across provider I/O."""
from collections.abc import Iterable
from datetime import datetime
import time

from nycti.chat.context import ChatContextBuilder, PreparedChatContext, should_retrieve_personal_memories_for_prompt
from nycti.db.session import Database
from nycti.timing import elapsed_ms


async def prepare_chat_context(
    builder: ChatContextBuilder, database: Database, *, guild_id: int | None, user_id: int,
    prompt: str, context_text: str, include_memories: bool, mentioned_user_ids: Iterable[int] = (),
    now: datetime | None = None, timing_metrics: dict[str, int] | None = None,
) -> PreparedChatContext:
    preparation_started = time.perf_counter()
    service = builder.memory_service
    mentions = tuple(mentioned_user_ids)
    embedding, embedding_ms = None, 0

    async def resolve(session):
        return await builder.resolve_members(
            session, guild_id=guild_id, user_id=user_id, prompt=prompt, context_text=context_text,
            mentioned_user_ids=mentions, include_memories=include_memories, metrics=timing_metrics,
        )

    async def finish(session, members):
        prepared = await builder.prepare(
            session, guild_id=guild_id, user_id=user_id, prompt=prompt, context_text=context_text,
            include_memories=include_memories, members=members, now=now, timing_metrics=timing_metrics,
            prefetched_embedding=(embedding, embedding_ms),
        )
        if timing_metrics is not None:
            timing_metrics["ctx_prepare_ms"] = max(0, elapsed_ms(preparation_started) - embedding_ms)
        started = time.perf_counter()
        await session.commit()
        if timing_metrics is not None:
            timing_metrics["chat_commit_ms"] = elapsed_ms(started)
            timing_metrics["memory_retrieval_ms"] = prepared.memory_retrieval_ms
        return prepared

    async with database.session() as session:
        if not (include_memories and service.embedding_model and prompt.strip()):
            return await finish(session, await resolve(session))
        # Personal recall already justifies one shared embedding. Defer member lookup
        # until afterwards rather than loading identities we would have to discard.
        members = None if should_retrieve_personal_memories_for_prompt(prompt) else await resolve(session)
        if members is not None and not members.related_user_ids:
            return await finish(session, members)
        if not await service.is_enabled(session, user_id):
            return await finish(session, members or await resolve(session))
        await session.commit()

    started = time.perf_counter()
    embedding = await service.generate_retrieval_query_embedding(query=prompt)
    embedding_ms = elapsed_ms(started)
    # Opt-in, alias bindings and profile visibility can change during external work.
    async with database.session() as session:
        return await finish(session, await resolve(session))
