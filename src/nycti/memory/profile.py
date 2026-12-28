from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import UserSettings
from nycti.memory.filtering import contains_sensitive_pattern
from nycti.timezones import DEFAULT_TIMEZONE_NAME, resolve_timezone_name


MENTION_MARKER_RE = re.compile(
    r"(?:\buser_id=\d+\b|<@!?\d+>|@[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
MAX_PROFILE_CHARS = 1_600
# Compose fresh opt-in checks, never a cached list of members.
ENABLED_USERS = select(UserSettings.user_id).where(UserSettings.memory_enabled.is_(True)).correlate(None)

_FIELD_LABEL = re.compile(r"^(?:[-*] )?(?:\*\*)?(?P<name>[\w -]{1,30}):(?:\*\*)?\s*")
_REMOVE = r"remove|delete|drop|forget"
_EDIT = rf"add|append|put|save|{_REMOVE}|replace|change|update|edit|fix"
_DIRECT_EDIT = re.compile(rf"\b({_EDIT})\s+.+\s+my (?:personal |saved |compact )?profile\b")
_NOT_MY_EDIT = re.compile(rf"\b(?:don['’]?t|do not|never)\s+(?:{_EDIT})\b|['’]s (?:saved )?profile\b")


@dataclass(frozen=True, slots=True, repr=False)
class ProfileEdit:
    """Caller-owned evidence and a compare-and-swap snapshot, not a command parser."""
    before: str | None
    prompt: str
    history: str
    recent: str

    @classmethod
    def requested(
        cls, prompt: str, profile: str | None, recent: str = "", caller_history: tuple[str, ...] = (),
    ) -> ProfileEdit:
        # Only real messages from this Discord account can supply new facts.
        return cls("" if profile == "(none)" else profile, prompt.casefold(), "\n".join(caller_history).casefold(), recent)

    @property
    def direct(self) -> bool:
        """Catch unverified acknowledgments of explicit commands. Not a gate on tool use."""
        return bool(_DIRECT_EDIT.search(self.prompt))

    def apply(self, action: str, old: str, new: str, also_remove: tuple[str, ...] = ()) -> str:
        if self.before is None:
            raise ValueError("Enable memory first with /memory enable:true.")
        if not self.prompt.strip() or _NOT_MY_EDIT.search(self.prompt):
            raise ValueError("I can only change your own profile when you ask.")
        direct = _DIRECT_EDIT.search(self.prompt)
        if direct and ((direct[1] == "replace" and action != "replace")
                       or (re.fullmatch(_REMOVE, direct[1]) and action == "add")):
            raise ValueError("That edit doesn't match your request.")
        # Shortening a field is a deletion, not an assertion of a new fact.
        label = _FIELD_LABEL.match(old)
        kept = new.removeprefix(label[0]) if label else new
        if new and (not kept or (kept.casefold() not in self.prompt
                                 and kept.casefold() not in self.history and kept not in old)):
            raise ValueError("What should the new wording be?")
        lines = self.before.splitlines()
        if action == "add":
            if any(line.lstrip("-* ").casefold() == new.lstrip("-* ").casefold() for line in lines):
                raise ValueError("That line is already in your profile.")
            lines.append(new)
        else:
            phrases = (old, *also_remove)
            if action == "remove" and len(re.findall(rf"\b(?:{_REMOVE})\b", self.prompt)) > len(phrases):
                raise ValueError("I couldn't match all the requested changes.")
            for phrase in phrases:
                if not self._referenced(phrase, lines):
                    raise ValueError("Which part should I change?")
            _edit_phrases(lines, phrases, new)
        edited = "\n".join(lines)
        if edited == self.before:
            raise ValueError("That is already in your profile.")
        if len(edited) > MAX_PROFILE_CHARS:
            raise ValueError(f"That would exceed the {MAX_PROFILE_CHARS}-character profile limit.")
        return edited

    def _referenced(self, phrase: str, lines: list[str]) -> bool:
        """The caller can identify a value or its field without repeating the saved line."""
        target = _FIELD_LABEL.sub("", phrase).lstrip("-* ").casefold()
        if not target:
            return False
        if target in self.history or (self.direct and target in self.recent.casefold()):
            return True
        evidence = self.prompt + "\n" + self.history
        if target in self.prompt and ("my profile" in evidence or self.direct):
            return True
        return any(
            phrase in line and (label := _FIELD_LABEL.match(line))
            and f"my {label['name'].casefold()}" in evidence
            for line in lines
        )


def _edit_phrases(lines: list[str], phrases: tuple[str, ...], replacement: str) -> None:
    # Locate every span before changing anything. Descending offsets keep the other spans valid.
    spans = []
    for phrase in phrases:
        matches = [(i, line.index(phrase), line.rindex(phrase)) for i, line in enumerate(lines) if phrase in line]
        if not phrase or len(matches) != 1 or matches[0][1] != matches[0][2]:
            raise ValueError("Each phrase must match exactly once in your profile.")
        i, start, _ = matches[0]
        spans.append((i, start, start + len(phrase)))
    last = None
    for i, start, end in sorted(spans, reverse=True):
        if last and last[0] == i and end > last[1]:
            raise ValueError("Please give non-overlapping phrases to remove.")
        last = (i, start)
        left, right = lines[i][:start], lines[i][end:]
        # Consume only the separator adjoining a deleted item, never punctuation elsewhere.
        if not replacement:
            if right.startswith((",", ";", "/", "|")):
                right = right[1:]
            elif not right.strip():
                left = left.rstrip().rstrip(",;/|")
        lines[i] = left + replacement + right
    for i in sorted({i for i, _, _ in spans}, reverse=True):
        line = " ".join(lines[i].split())
        if not replacement and (not line.strip("-* ") or _FIELD_LABEL.fullmatch(line)):
            del lines[i]
        else:
            lines[i] = line


def _normalized_lines(text: str) -> list[str]:
    """Non-empty lines with internal whitespace collapsed."""
    return [line for line in (" ".join(raw.split()) for raw in text.splitlines()) if line]


def clean_profile_markdown(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("markdown"):
            cleaned = cleaned[8:].strip()
    return "\n".join(_normalized_lines(cleaned))[:MAX_PROFILE_CHARS]


def strip_noncaller_profile_lines(profile_md: str) -> str:
    return "\n".join(line for line in _normalized_lines(profile_md) if not MENTION_MARKER_RE.search(line))


def strip_sensitive_profile_lines(profile_md: str) -> str:
    return "\n".join(
        line for line in profile_md.splitlines() if line.strip() and not contains_sensitive_pattern(line)
    )


@dataclass(frozen=True, slots=True)
class MemoryPromptSettings:
    user_id: int
    timezone_name: str
    memory_enabled: bool
    personal_profile_md: str
    market_watchlist: tuple[str, ...] | None


class MemoryPreferences:
    """Caller-owned settings. Authorization reads never create a settings row."""

    async def _user_settings(self, session: AsyncSession, user_id: int) -> UserSettings:
        stmt = select(UserSettings).where(UserSettings.user_id == user_id).execution_options(populate_existing=True)
        settings = await session.scalar(stmt)
        if settings is None:
            settings = UserSettings(user_id=user_id, memory_enabled=False, timezone_name=DEFAULT_TIMEZONE_NAME)
            session.add(settings)
            await session.flush()
        return settings

    @staticmethod
    async def is_enabled(session: AsyncSession, user_id: int) -> bool:
        return await session.scalar(ENABLED_USERS.where(UserSettings.user_id == user_id)) is not None

    async def get_enabled_user_ids(
        self, session: AsyncSession, *, user_ids: Iterable[int] | None,
    ) -> tuple[int, ...]:
        stmt = ENABLED_USERS
        if user_ids is not None:
            wanted = tuple(dict.fromkeys(user_ids))
            if not wanted:
                return ()
            stmt = stmt.where(UserSettings.user_id.in_(wanted))
        return tuple(await session.scalars(stmt))

    async def set_enabled(self, session: AsyncSession, user_id: int, enabled: bool) -> bool:
        settings = await self._user_settings(session, user_id)
        settings.memory_enabled = enabled
        await session.flush()
        return settings.memory_enabled

    async def get_prompt_settings(self, session: AsyncSession, user_id: int) -> MemoryPromptSettings:
        """Load prompt-facing user settings with one database lookup."""
        settings = await self._user_settings(session, user_id)
        watchlist = settings.market_watchlist
        return MemoryPromptSettings(
            user_id=user_id, market_watchlist=tuple(watchlist) if watchlist is not None else None,
            timezone_name=resolve_timezone_name(settings.timezone_name),
            memory_enabled=settings.memory_enabled,
            personal_profile_md=settings.personal_profile_md.strip(),
        )

    async def get_timezone_name(self, session: AsyncSession, user_id: int) -> str:
        return (await self.get_prompt_settings(session, user_id)).timezone_name

    async def set_timezone_name(self, session: AsyncSession, user_id: int, timezone_name: str) -> str:
        settings = await self._user_settings(session, user_id)
        settings.timezone_name = resolve_timezone_name(timezone_name)
        await session.flush()
        return settings.timezone_name

    async def get_personal_profile_md(self, session: AsyncSession, user_id: int) -> str:
        return (await self.get_prompt_settings(session, user_id)).personal_profile_md

    async def apply_personal_profile_update(
        self, session: AsyncSession, *, user_id: int, profile_md: str, expected_profile: str | None = None,
        allow_empty: bool = False,
    ) -> bool:
        """Persist an explicit profile edit after opt-in and optimistic-state checks."""
        cleaned = strip_sensitive_profile_lines(strip_noncaller_profile_lines(clean_profile_markdown(profile_md)))
        if not cleaned and not (allow_empty and profile_md == ""):
            return False
        stmt = update(UserSettings).where(UserSettings.user_id == user_id, UserSettings.memory_enabled.is_(True))
        if expected_profile is not None:
            # Don't silently drop a line, or overwrite a concurrent edit/opt-out.
            if cleaned != profile_md:
                raise ValueError("Use a non-sensitive profile note without mentions or markup fences.")
            stmt = stmt.where(UserSettings.personal_profile_md == expected_profile)
        result = await session.scalar(stmt.values(personal_profile_md=cleaned).returning(UserSettings.user_id))
        return result is not None

    async def clear_personal_profile(self, session: AsyncSession, user_id: int) -> bool:
        settings = await self._user_settings(session, user_id)
        had_profile = bool(settings.personal_profile_md.strip())
        settings.personal_profile_md = ""
        await session.flush()
        return had_profile

    async def _prompt_settings_for(
        self, session: AsyncSession, user_id: int, settings: MemoryPromptSettings | None,
    ) -> MemoryPromptSettings | None:
        """Reject mismatched or disabled snapshots. The read itself must enforce current opt-in."""
        current = settings or await self.get_prompt_settings(session, user_id)
        return current if current.user_id == user_id and current.memory_enabled else None
