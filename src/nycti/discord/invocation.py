from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class InvocationMode(StrEnum):
    MENTION_REPLY = "mention_reply"
    EXPLICIT_NAME = "explicit_name"


class InvocationReason(StrEnum):
    MENTION = "mention"
    REPLY = "reply"
    EXPLICIT_NAME = "explicit_name"


def has_explicit_name_prefix(content: str, *, invocation_name: str) -> bool:
    return _explicit_name_prefix_re(invocation_name).match(content) is not None


def strip_explicit_name_prefix(content: str, *, invocation_name: str) -> str:
    return _explicit_name_prefix_re(invocation_name).sub("", content, count=1).strip()


@dataclass(slots=True, frozen=True)
class DiscordInvocationPolicy:
    modes: frozenset[str]
    invocation_name: str
    configured_guild_id: int | None

    async def reason_for(
        self,
        message: Any,
        *,
        bot_user: Any,
    ) -> InvocationReason | None:
        guild = getattr(message, "guild", None)
        author = getattr(message, "author", None)
        if (
            bot_user is None
            or author is None
            or bool(getattr(author, "bot", False))
            or guild is None
            or (
                self.configured_guild_id is not None
                and getattr(guild, "id", None) != self.configured_guild_id
            )
        ):
            return None

        bot_user_id = getattr(bot_user, "id", None)
        if InvocationMode.MENTION_REPLY.value in self.modes:
            if await _replies_to(message, bot_user_id):
                return InvocationReason.REPLY
            if _mentions_user(message, bot_user_id):
                return InvocationReason.MENTION
        if (
            InvocationMode.EXPLICIT_NAME.value in self.modes
            and has_explicit_name_prefix(
                str(getattr(message, "content", "")),
                invocation_name=self.invocation_name,
            )
        ):
            return InvocationReason.EXPLICIT_NAME
        return None


async def _replies_to(message: Any, user_id: Any) -> bool:
    reference = getattr(message, "reference", None)
    message_id = getattr(reference, "message_id", None)
    if message_id is None or user_id is None:
        return False
    referenced = getattr(reference, "resolved", None)
    if referenced is None:
        try:
            referenced = await message.channel.fetch_message(message_id)
        except Exception:
            # A failed lookup is not a reply; an explicit mention or name still counts.
            return False
    return getattr(getattr(referenced, "author", None), "id", None) == user_id


def _explicit_name_prefix_re(invocation_name: str) -> re.Pattern[str]:
    escaped_name = re.escape(invocation_name.strip())
    return re.compile(
        rf"^\s*(?:(?:hey|hi|hello|yo)\s+)?{escaped_name}"
        rf"(?=$|[^A-Za-z0-9_])(?:\s*[,;:!?\-—]+\s*|\s+|$)",
        re.IGNORECASE,
    )


def _mentions_user(message: Any, user_id: Any) -> bool:
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        return False
    return any(
        getattr(mentioned_user, "id", None) == user_id
        for mentioned_user in getattr(message, "mentions", ()) or ()
    )
