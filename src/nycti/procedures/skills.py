"""Explicit personal methods. These do not enter the background guild learner or its cache."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import ProcedureMemory, UserSettings
from nycti.memory.filtering import contains_sensitive_pattern
from nycti.procedures.policy import (
    MAX_PROCEDURE_STEP_CHARS, MAX_PROCEDURE_STEPS,
    PROCEDURE_STATUS_CANDIDATE, PROCEDURE_STATUS_VALIDATED, parse_procedure_ids,
)

if TYPE_CHECKING:
    from nycti.db.session import Database

MAX_SKILLS = 6
MAX_NAME = 64


def _personal(guild_id: int, owner: int):
    return select(ProcedureMemory).where(
        ProcedureMemory.guild_id == guild_id, ProcedureMemory.owner_settings_id == owner,
    )


async def skill_names(session: AsyncSession, guild_id: int, owner: int) -> tuple[str, ...]:
    names = await session.scalars(_personal(guild_id, owner).with_only_columns(ProcedureMemory.task_pattern)
                                  .where(ProcedureMemory.status == PROCEDURE_STATUS_VALIDATED)
                                  .order_by(ProcedureMemory.task_pattern).limit(MAX_SKILLS))
    return tuple(names)


def _method_line(value: str, limit: int) -> bool:
    # Methods are plain prose. No quantities, links, mentions, markup or copied identifiers.
    return (isinstance(value, str) and 0 < len(value) <= limit and value == " ".join(value.split())
            and any(c.isalpha() for c in value) and all(c.isalpha() or c in " ,.'’-:()" for c in value)
            and not contains_sensitive_pattern(value))


@dataclass(frozen=True, slots=True)
class SkillChange:
    name: str
    steps: tuple[str, ...]
    owner: int
    previous: tuple[int, datetime] | None

    def validate(self) -> None:
        if (not _method_line(self.name, MAX_NAME) or not isinstance(self.steps, tuple)
                or len(self.steps) > MAX_PROCEDURE_STEPS
                or any(not _method_line(step, MAX_PROCEDURE_STEP_CHARS) for step in self.steps)
                or not self.owner or not (self.steps or self.previous)):
            raise ValueError("Use a short generic method in plain words without personal details, numbers or links.")

    @property
    def operation(self) -> str:
        return "forget" if not self.steps else "replace" if self.previous else "save"


async def _owner(session: AsyncSession, user_id: int) -> int:
    owner = await session.scalar(select(UserSettings.id).where(
        UserSettings.user_id == user_id, UserSettings.memory_enabled.is_(True),
    ))
    if not owner:
        raise ValueError("Enable memory with /memory enable:true first.")
    return owner


def _key(owner: int, name: str) -> str:
    return sha256(f"personal:{owner}:{name.casefold()}".encode()).hexdigest()


async def read_skill(session: AsyncSession, guild_id: int, user_id: int, name: str) -> tuple[int, ProcedureMemory | None]:
    owner = await _owner(session, user_id)
    row = await session.scalar(_personal(guild_id, owner).where(ProcedureMemory.task_key == _key(owner, name)))
    return owner, row


def revision(row: ProcedureMemory | None) -> tuple[int, datetime] | None:
    return (row.id, row.updated_at) if row else None


async def apply_skill(database: Database, change: SkillChange, guild_id: int, user_id: int) -> str:
    """Called only after consuming a one-shot, requester-bound confirmation."""
    change.validate()
    async with database.session() as session:
        owner, row = await read_skill(session, guild_id, user_id, change.name)
        if owner != change.owner or revision(row) != change.previous:
            return "That method changed. Nothing saved; request a new preview."
        if row:
            await session.delete(row)
            await session.flush()  # A replacement gets a new ID so old feedback cannot demote it.
        if change.steps:
            if len(await skill_names(session, guild_id, owner)) >= MAX_SKILLS:
                return f"Nothing saved. Forget an existing method first (limit {MAX_SKILLS})."
            session.add(ProcedureMemory(
                guild_id=guild_id, owner_settings_id=owner, task_pattern=change.name,
                task_key=_key(owner, change.name), steps=list(change.steps),
                status=PROCEDURE_STATUS_VALIDATED, success_count=0, success_streak=0,
            ))
        await session.commit()
    return "Saved your personal method." if change.steps else "Forgot your personal method."


async def demote_skills(database: Database, guild_id: int, user_id: int, ids: object) -> None:
    if not (selected := parse_procedure_ids(ids)):
        return
    async with database.session() as session:
        await session.execute(update(ProcedureMemory).where(
            ProcedureMemory.id.in_(selected), ProcedureMemory.guild_id == guild_id,
            ProcedureMemory.owner_settings_id.in_(select(UserSettings.id).where(UserSettings.user_id == user_id)),
            ProcedureMemory.status == PROCEDURE_STATUS_VALIDATED,
        ).values(status=PROCEDURE_STATUS_CANDIDATE, failure_count=ProcedureMemory.failure_count + 1))
        await session.commit()
