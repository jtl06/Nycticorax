from __future__ import annotations

from collections.abc import Iterable
import logging
from typing import Any

from nycti.chat.action_confirmation import EmojiImportAction
from nycti.discord.emoji_import import can_create_emoji, emoji_import_lock, fetch_emoji_image
from nycti.emoji_catalog import ObservedEmoji, emoji_flags, use_count

LOGGER = logging.getLogger(__name__)
DAY = 86400


def popularity(stats: dict, now: float) -> float:
    return float(stats.get("score", 0)) * 0.5 ** (max(0, now - stats.get("last_used", now)) / (7 * DAY))


def import_candidate(state: dict, source: str) -> bool:
    return (not emoji_flags(state, source).get("blocked") and source not in state.get("managed", {})
            and use_count(state.get("usage", {}).get(source, {})) >= 2)


def image_approved(state: dict, source: str, now: float) -> bool:
    safety = state.get("image_safety", {}).get(source, {})
    return safety.get("approved") is True and now - safety.get("checked_at", 0) <= 7 * DAY


def import_conflict(emojis: Iterable[Any], source_id: int, imported_id: int | None, name: str) -> bool:
    ids = {source_id, imported_id}
    folded = name.casefold()
    return any(item.id in ids or item.name.casefold() == folded for item in emojis)


def rotation_victim(state: dict, candidate: str, now: float, protected_ids: set[str]) -> str | None:
    usage = state.get("usage", {})
    candidate_score = popularity(usage.get(candidate, {}), now)
    eligible = []
    for source, owned in state.get("managed", {}).items():
        if (not owned.get("id") or emoji_flags(state, source).get("pinned")
                or source in protected_ids or str(owned["id"]) in protected_ids):
            continue
        stats = usage.get(source, {})
        if now - max(owned["created_at"], stats.get("last_used", owned["created_at"])) < 7 * DAY:
            continue
        score = popularity(stats, now)
        if candidate_score > max(1.0, score * 2):
            eligible.append((score, source))
    return min(eligible)[1] if eligible else None


async def maintain_emoji_pool(bot: Any, guild: Any, emoji: ObservedEmoji, *, now: float) -> None:
    limit = min(20, max(0, bot.settings.emoji_auto_import_limit))
    if not limit or guild.id != bot.settings.discord_guild_id:
        return
    async with emoji_import_lock(bot):
        catalog = bot.emoji_catalog
        state = await catalog.learning_state(guild.id)
        source = str(emoji.id)
        if not import_candidate(state, source) or not image_approved(state, source, now):
            return
        me = await guild.fetch_member(bot.user.id)
        if not can_create_emoji(me):
            return
        existing = await guild.fetch_emojis()
        if import_conflict(existing, emoji.id, catalog.imported_id(guild.id, emoji.id), emoji.name):
            return
        owned = state.get("managed", {})
        if len(owned) > limit:
            return  # Lowering the limit never causes a mass deletion.
        victim = old = None
        if len(owned) == limit:
            victim = rotation_victim(state, source, now, catalog.override_ids(guild.id))
            if not victim or now - state.get("last_rotation", 0) < DAY:
                return
            record = owned[victim]
            old = next((item for item in existing if item.id == record["id"]), None)
            if (old is None or getattr(getattr(old, "user", None), "id", None) != bot.user.id
                    or old.name != record["name"] or getattr(old, "roles", ())):
                return  # Ledger membership AND Discord creator identity are required to delete.
        if sum(item is not old and item.animated == emoji.animated for item in existing) >= guild.emoji_limit:
            return
        image = await fetch_emoji_image(EmojiImportAction(emoji.id, emoji.name, emoji.animated))
        # Re-read admin controls after network waits, then hold the catalog lock through
        # the write so a concurrent pin cannot race the deletion.
        async with catalog.edit_section(guild.id, "learning") as latest:
            if not import_candidate(latest, source) or not image_approved(latest, source, now):
                return
            if victim:
                if (old is None or latest.get("managed", {}).get(victim) != owned[victim]
                        or rotation_victim(latest, source, now, catalog.override_ids(guild.id)) != victim):
                    return
                await old.delete(reason="Nycti managed emoji pool: unused for a week; replaced by a more popular emoji")
                latest["managed"].pop(victim)
                latest["last_rotation"] = now
            # Reserve a slot durably BEFORE the non-idempotent create request. A timeout
            # leaves a visible pending slot instead of risking duplicate uploads on restart.
            latest.setdefault("managed", {})[source] = {
                "id": None, "name": emoji.name, "created_at": now, "animated": emoji.animated,
            }
        created = await guild.create_custom_emoji(name=emoji.name, image=image, reason="Nycti popular-emoji managed pool")

        async with catalog.edit_section(guild.id, "learning") as learning:
            learning["managed"][source]["id"] = created.id
        await catalog.record_import(guild.id, emoji.id, created.id)
        LOGGER.info("Emoji pool imported guild=%s source=%s target=%s replaced=%s.", guild.id, emoji.id, created.id, victim)
