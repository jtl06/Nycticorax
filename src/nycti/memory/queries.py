"""Shared SQL predicates for durable memory reads and maintenance."""
from datetime import datetime
from typing import Any

from sqlalchemy import and_, desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory
from nycti.memory.lifecycle import ACTIVE_MEMORY_STATUS, MemoryKind, active_memory_fields
from nycti.memory.visibility import MemoryVisibility


def window_open(now: datetime) -> Any:
    """Neither ``expires_at`` nor ``valid_until`` has passed (NULL means open-ended)."""
    return and_(
        or_(Memory.expires_at.is_(None), Memory.expires_at > now),
        or_(Memory.valid_until.is_(None), Memory.valid_until > now),
    )


def active_rows(*clauses: Any) -> Any:
    return select(Memory).where(Memory.status == ACTIVE_MEMORY_STATUS, *clauses)


def newest(stmt: Any) -> Any:
    return stmt.order_by(desc(Memory.updated_at), desc(Memory.created_at))


def owner_scope(user_id: int, guild_id: int | None, visibility: MemoryVisibility, kind: MemoryKind) -> list[Any]:
    """One owner's rows of a kind; shared scopes are guild-bound."""
    clauses: list[Any] = [
        Memory.user_id == user_id,
        Memory.visibility == visibility.value,
        Memory.memory_kind == kind.value,
    ]
    if visibility is not MemoryVisibility.PRIVATE:
        clauses.append(Memory.guild_id == guild_id)
    return clauses


async def insert_memory(session: AsyncSession, now: datetime, **fields: Any) -> Memory:
    memory = Memory(**active_memory_fields(now, **fields))
    session.add(memory)
    await session.flush()
    return memory
