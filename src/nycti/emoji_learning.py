from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import logging
import hashlib
import time
from typing import Any

from nycti.background_worker import BoundedBackgroundWorker
from nycti.discord.channel_access import is_public_channel
from nycti.discord.emoji_pool import (
    DAY, image_approved, import_candidate, import_conflict, maintain_emoji_pool, popularity,
)
from nycti.emoji_catalog import (
    MAX_OBSERVED, ObservedEmoji, distinct_emojis, emoji_flags, parse_emoji, trim_oldest,
    use_count,
)
from nycti.emoji_meaning import assess_emoji, safe_meaning, safe_usage_text

LOGGER = logging.getLogger(__name__)
ASSESSMENTS_PER_DAY = 4
MAX_USES_PER_EMOJI = 64


def learning_enabled(settings: Any, guild_id: int) -> bool:
    return bool(settings.emoji_learning_enabled and settings.openai_vision_model
                and guild_id == settings.discord_guild_id)


def _can_infer_meaning(state: dict, source: str) -> bool:
    flags = emoji_flags(state, source)
    return not (flags.get("blocked") or flags.get("meaning_disabled")
                or state.get("meanings", {}).get(source, {}).get("manual"))


def emoji_use_key(kind: str, message_id: int, user_id: int) -> str:
    return hashlib.sha256(f"{kind}:{message_id}:{user_id if kind == 'reaction' else ''}".encode()).hexdigest()[:24]


def redact_members(text: str, people: list[Any]) -> str:
    for person in people:
        for name in (getattr(person, "display_name", ""), getattr(person, "name", "")):
            if name:
                text = text.replace(name, "[member]")
    return text


@dataclass(frozen=True)
class EmojiUse:
    guild_id: int
    message_id: int
    user_id: int
    emojis: tuple[ObservedEmoji, ...]
    context: str
    timestamp: float
    kind: str = "message"

    def record(self, learning: dict, source: str) -> bool:
        usage = learning.setdefault("usage", {})
        old = usage.get(source, {})
        key = emoji_use_key(self.kind, self.message_id, self.user_id)
        recent = old.get("recent_uses", [])
        last_message = old.get("last_message", 0)
        is_message = self.kind == "message"
        if (key in recent or key in old.get("history_uses", [])
                or (is_message and self.message_id <= last_message)):
            return False
        usage[source] = {
            **old,
            "score": popularity(old, self.timestamp) + 1, "last_used": self.timestamp,
            "messages": old.get("messages", 0) + int(is_message),
            "reactions": old.get("reactions", 0) + int(self.kind == "reaction"),
            "uses": use_count(old) + 1,
            "recent_uses": [*recent, key][-MAX_USES_PER_EMOJI:],
            "last_message": self.message_id if is_message else last_message,
            "assessed_at": old.get("assessed_at", 0), "assessed_messages": old.get("assessed_messages", 0),
            "safety_attempt_at": old.get("safety_attempt_at", 0),
        }
        trim_oldest(usage, "last_used", keep=learning.get("managed", {}))
        return True


@dataclass
class UsageEvidence:
    # Context and message IDs exist only in this small expiring RAM window.
    samples: deque = field(default_factory=lambda: deque(maxlen=8))

    def add(self, job: EmojiUse) -> None:
        while self.samples and job.timestamp - self.samples[0][0] > 7 * DAY:
            self.samples.popleft()
        # Empty reactions and repeated captions count toward popularity, but
        # shouldn't evict independent evidence for a meaning.
        if not job.context or any(s[1] == job.message_id or s[2] == job.context for s in self.samples):
            return
        self.samples.append((job.timestamp, job.message_id, job.context))

    def ready(self) -> bool:
        return len(self.samples) >= 3 and self.samples[-1][0] - self.samples[0][0] >= 60

    def examples(self) -> tuple[str, ...]:
        return tuple(sample[2] for sample in reversed(self.samples))[:3]


class EmojiLearner:
    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.evidence: dict[tuple[int, int], UsageEvidence] = {}
        self.jobs = BoundedBackgroundWorker[EmojiUse](
            handler=self.run, name="nycti-emoji-learning", maxsize=32, logger=LOGGER,
            error_label="Emoji learning / managed pool",
        )

    def schedule(self, message: Any) -> bool:
        if message.author.bot or not learning_enabled(self.bot.settings, message.guild.id):
            return False
        # Learned hints are guild-wide: don't learn them from private channel conversations.
        if not is_public_channel(message.channel, message.guild.default_role):
            return False
        emojis = distinct_emojis(message.content, 4)
        if not emojis:
            return False
        previous = []
        for item in reversed(self.bot.cached_messages):
            if (item.channel.id == message.channel.id and not item.author.bot and item.id < message.id
                    and (message.created_at - item.created_at).total_seconds() <= 120):
                previous.append(item)
                if len(previous) == 2:
                    break
        texts = [cleaned for item in [*reversed(previous), message]
                 if (cleaned := safe_usage_text(redact_members(item.content, [item.author, *item.mentions])))]
        job = EmojiUse(message.guild.id, message.id, message.author.id, emojis, " / ".join(texts)[-480:],
                       message.created_at.timestamp())
        return self.jobs.submit(job)

    async def close(self) -> None:
        await self.jobs.close()
        self.evidence.clear()

    async def schedule_reaction(self, payload: Any) -> bool:
        bot = self.bot
        if (not learning_enabled(bot.settings, payload.guild_id) or not payload.emoji.is_custom_emoji()
                or payload.user_id == bot.user.id):
            return False
        guild = bot.get_guild(payload.guild_id)
        if guild is None:
            return False
        channel = guild.get_channel_or_thread(payload.channel_id)
        if channel is None or not is_public_channel(channel, guild.default_role):
            return False
        member = payload.member or guild.get_member(payload.user_id) or await guild.fetch_member(payload.user_id)
        if member.bot:
            return False
        emoji = parse_emoji(str(payload.emoji))
        if emoji is None:
            return False
        # Count uncached reactions too; context is optional and never fetched merely
        # to count usage. A missing cache entry does not block image-safety review.
        message = next((item for item in reversed(bot.cached_messages) if item.id == payload.message_id), None)
        context = ""
        if message is not None and not message.author.bot:
            context = redact_members(safe_usage_text(message.content), [message.author, *message.mentions])
        await bot.emoji_catalog.observe(guild.id, emoji.token)
        return self.jobs.submit(EmojiUse(guild.id, payload.message_id, payload.user_id, (emoji,), context,
                                        time.time(), kind="reaction"))

    async def run(self, job: EmojiUse) -> None:
        bot = self.bot
        if (not bot.settings.emoji_learning_enabled or job.guild_id != bot.settings.discord_guild_id
                or time.time() - job.timestamp > DAY):
            return
        catalog = bot.emoji_catalog
        guild = bot.get_guild(job.guild_id)
        if guild is None:
            return
        await catalog.load(job.guild_id)
        for key, window in list(self.evidence.items()):
            if window.samples and job.timestamp - window.samples[-1][0] > 7 * DAY:
                del self.evidence[key]
        for emoji in job.emojis:
            source_id = catalog.source_id(job.guild_id, emoji.id)
            source = str(source_id)
            key = (job.guild_id, source_id)
            evidence = self.evidence.setdefault(key, UsageEvidence())
            evidence.add(job)
            while len(self.evidence) > MAX_OBSERVED:
                del self.evidence[next(iter(self.evidence))]

            async with catalog.edit_section(job.guild_id, "learning") as learning:
                if not job.record(learning, source):
                    continue
            state = await catalog.learning_state(job.guild_id)
            if emoji_flags(state, source).get("blocked"):
                continue
            try:
                await self.try_import(guild, emoji, source_id, state)
            except Exception:
                LOGGER.exception("Emoji auto-import check failed guild=%s source=%s.", guild.id, source)
            if not evidence.ready() or not _can_infer_meaning(state, source):
                continue
            if not await self.reserve_assessment(job.guild_id, source, time.time()):
                continue
            result = await assess_emoji(bot, guild_id=job.guild_id, emoji=emoji, examples=evidence.examples())

            async with catalog.edit_section(job.guild_id, "learning") as learning:
                # An admin edit made while the model was running always wins.
                meanings = learning.setdefault("meanings", {})
                if not _can_infer_meaning(learning, source):
                    continue
                if result is None:
                    meanings.pop(source, None)
                else:
                    meanings[source] = {**result, "updated_at": time.time(), "qualified": True}
                trim_oldest(meanings, "updated_at")

    async def try_import(self, guild: Any, emoji: ObservedEmoji, source_id: int, state: dict) -> None:
        catalog = self.bot.emoji_catalog
        source = str(source_id)
        if self.bot.settings.emoji_auto_import_limit == 0 or not import_candidate(state, source):
            return
        if import_conflict(guild.emojis, source_id, catalog.imported_id(guild.id, source_id), emoji.name):
            return
        now = time.time()
        if not image_approved(state, source, now):
            if not await self.reserve_assessment(guild.id, source, now, safety_only=True):
                return
            result = await assess_emoji(self.bot, guild_id=guild.id, emoji=emoji, examples=(), safety_only=True)
            approved = result is not None and result.get("approved") is True

            async with catalog.edit_section(guild.id, "learning") as learning:
                safety_checks = learning.setdefault("image_safety", {})
                safety_checks[source] = {"approved": approved, "checked_at": now}
                trim_oldest(safety_checks, "checked_at")
            LOGGER.info("Emoji image safety guild=%s source=%s approved=%s uses=%s.",
                        guild.id, source, approved, use_count(state["usage"][source]))
            if not approved:
                return
        candidate = catalog.observed_emoji(guild.id, source_id) or emoji
        await maintain_emoji_pool(self.bot, guild, candidate, now=time.time())

    async def reserve_assessment(self, guild_id: int, source: str, now: float, *, manual: bool = False,
                                 safety_only: bool = False) -> bool:
        async with self.bot.emoji_catalog.edit_section(guild_id, "learning") as learning:
            daily = learning.setdefault("daily", {})
            day = int(now // DAY)
            if daily.get("day") != day:
                daily.update(day=day, assessments=0)
            usage = learning.setdefault("usage", {}).get(source, {})
            if daily.get("assessments", 0) >= ASSESSMENTS_PER_DAY:
                return False
            uses = use_count(usage)
            if safety_only and now - usage.get("safety_attempt_at", 0) < DAY:
                return False
            if not manual and not safety_only and (now - usage.get("assessed_at", 0) < 7 * DAY
                               or uses - usage.get("assessed_messages", 0) < 3):
                return False
            daily["assessments"] = daily.get("assessments", 0) + 1
            if usage:
                if safety_only:
                    usage["safety_attempt_at"] = now
                else:
                    usage.update(assessed_at=now, assessed_messages=uses)
            return True

    async def set_meaning(self, guild: Any, emoji: ObservedEmoji, meaning: str) -> str:
        if not safe_meaning(meaning):
            raise ValueError("Use a short generic meaning without personal details, links, IDs, or values.")
        source = str(self.bot.emoji_catalog.source_id(guild.id, emoji.id))
        if not await self.reserve_assessment(guild.id, source, time.time(), manual=True):
            return "Today's emoji assessment budget is used up. Try tomorrow."
        result = await assess_emoji(self.bot, guild_id=guild.id, emoji=emoji, examples=(), explicit_meaning=meaning)
        if result is None:
            return "Couldn't validate that meaning from the emoji. Nothing changed."

        async with self.bot.emoji_catalog.edit_section(guild.id, "learning") as learning:
            meanings = learning.setdefault("meanings", {})
            if source not in meanings and len(meanings) >= MAX_OBSERVED:
                raise ValueError("Emoji meaning limit reached; forget an old meaning first.")
            meanings[source] = {**result, "manual": True, "updated_at": time.time()}
            learning.setdefault("flags", {}).setdefault(source, {})["meaning_disabled"] = False
        return f"Emoji meaning override saved: {result['meaning']}"
