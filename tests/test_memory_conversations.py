"""Offline conversations through the real background writer, SQLite and foreground context."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import func, select

from db_fakes import DatabaseCase
from nycti.chat.context_session import prepare_chat_context
from nycti.db.models import Memory, UsageEvent
from nycti.llm.types import EmbeddingResult, LLMResult, LLMUsage
from nycti.memory.background import BackgroundMemoryWriter
from nycti.runtime import Runtime, build_application


def fact(evidence, key, value, *, category="preference", **overrides):
    return dict(
        evidence=evidence, predicate=key, value=value, memory=value, category=category, confidence=0.95,
        visibility="lore" if category == "lore" else "private",
    ) | overrides


class MemoryConversationTests(DatabaseCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.model = AsyncMock()
        self.agent, services = build_application(
            Runtime(self.settings, self.database, SimpleNamespace(complete_chat=self.model))
        )
        self.addAsyncCleanup(self.agent.close)
        self.memory = services.memory
        self.writer = BackgroundMemoryWriter(
            settings=self.settings, database=self.database, memory_service=self.memory,
        )
        self.addAsyncCleanup(self.writer.close)
        async with self.sessions() as db:
            for owner in (1, 2, 3):
                await self.memory.set_enabled(db, owner, True)
            await db.commit()

    async def say(self, author, message, *facts, guild=10, recent="", correction=False):
        self.model.return_value = LLMResult(
            json.dumps({"should_store": True, "contains_sensitive": False, "facts": facts}),
            LLMUsage("memory_extract", "local", 12, 8, 20, 0),
        )
        await self.writer.run(
            user_id=author, guild_id=guild, channel_id=20, source_message_id=100 + self.model.await_count,
            current_message=message, recent_context=recent, correction_context=correction,
        )

    async def ask(self, author, message, *, guild=10, recent="", mentions=()):
        return await prepare_chat_context(
            self.agent.context_builder, self.database, guild_id=guild, user_id=author,
            prompt=message, context_text=recent, include_memories=True, mentioned_user_ids=mentions,
        )

    async def test_one_turn_separates_personal_facts_and_shared_lore(self):
        editor = "I prefer Helix."
        project = "I'm building a synthesizer."
        lore = "We call broken deploys moon launches."
        await self.say(1, f"{editor} {project} {lore}",
                       fact(editor, "preferred_editor", "Uses Helix"),
                       fact(project, "synth_project", "Building a synthesizer", category="project"),
                       fact(lore, "deploy_nickname", "Broken deploys are moon launches", category="lore"))
        self.model.assert_awaited_once()
        async with self.sessions() as db:
            self.assertEqual(1, await db.scalar(select(func.count()).select_from(UsageEvent)))
            rows = list(await db.scalars(select(Memory)))
            self.assertEqual(3, len(rows))
            self.assertTrue(all(row.source_excerpt is None for row in rows))

        mine = await self.ask(1, "hello")
        self.assertIn("Uses Helix", mine.memory_snapshot_block)
        self.assertIn("Building a synthesizer", mine.memory_snapshot_block)
        other = await self.ask(2, "What do we call broken deploys?", mentions=(1,))
        self.assertIn("moon launches", other.memories_block)
        self.assertIn("lore; owner_user_id=1", other.memories_block)
        self.assertEqual((1, "(none)", ""), (
            len(other.retrieved_memories), other.mentioned_user_memories_block, other.memory_snapshot_block,
        ))
        self.assertNotIn("Helix", other.memories_block)
        async with self.sessions() as db:
            stored = await db.scalar(select(Memory).where(Memory.visibility == "lore"))
            self.assertEqual(1, stored.times_retrieved)
            await self.memory.set_enabled(db, 1, False)
            await db.commit()
        hidden = await self.ask(2, "What do we call broken deploys?", mentions=(1,))
        self.assertEqual(([], "", "(none)"), (
            hidden.retrieved_memories, hidden.memory_snapshot_block, hidden.mentioned_user_memories_block,
        ))

    async def test_mixed_correction_cannot_borrow_another_clauses_permissions(self):
        editor = "I prefer Helix."
        ticker = "I follow AMD."
        retract = "I no longer use Vim."
        await self.say(1, f"{editor} {ticker} {retract}",
                       fact(editor, "editor", "Helix", visibility="guild_shared"),
                       fact(ticker, "stocks", "Follows NVDA", ticker_symbols=["NVDA"]),
                       fact(retract, "old_editor", "", operation="retract"), correction=True)
        async with self.sessions() as db:
            rows = list(await db.scalars(select(Memory)))
            self.assertEqual([("private", "Helix")], [(row.visibility, row.summary) for row in rows])
            self.assertNotIn("corrected", rows[0].tags)

    async def test_corrections_use_scoped_keys_and_only_explicit_history_recalls_old_values(self):
        for owner, key, value in [(1, "preferred_editor", "Helix"), (2, "favorite_snack", "apples")]:
            text = f"I prefer {value}."
            await self.say(owner, text, fact(text, key, value))
        text = "I switched to Zed."
        await self.say(1, text, fact(text, "preferred_editor", "Zed"), recent="MemberB: My password is hidden")
        request = self.model.await_args.kwargs["messages"][-1]["content"]
        self.assertIn("private:preferred_editor", request)
        for hidden in ("favorite_snack", "apples", "Helix", "password"):
            self.assertNotIn(hidden, request)
        current = await self.ask(1, "What's my editor?", recent="MemberB: What was it previously?")
        self.assertEqual(["Zed"], [m.summary for m in current.retrieved_memories])
        self.assertNotIn("Helix", current.memory_snapshot_block)
        history = await self.ask(1, "What editor did I use before?")
        self.assertIn("status=superseded", history.memories_block)
        self.assertIn("Helix", history.memories_block)
        self.assertNotIn("Helix", history.memory_snapshot_block)

    async def test_two_embeddings_use_one_request_and_account_for_late_opt_out(self):
        self.memory.embedding_model = "vectors"
        usage = LLMUsage("memory_store_embed", "vectors", 6, 0, 6, 0)
        embeddings = EmbeddingResult([[0.1], [0.2]], usage)
        words = ["I prefer Helix.", "I prefer dark mode."]
        facts = [fact(words[0], "editor", "Helix"), fact(words[1], "theme", "Dark mode")]

        async def embed(**kwargs):
            if self.memory.llm_client.create_embedding.await_count == 2:
                async with self.sessions() as db:
                    await self.memory.set_enabled(db, 2, False)
                    await db.commit()
            return embeddings

        provider = self.memory.llm_client.create_embedding = AsyncMock(side_effect=embed)
        for author in (1, 2):
            await self.say(author, " ".join(words), *facts)
        self.assertEqual(2, provider.await_count)
        self.assertCountEqual(["Helix", "Dark mode"], provider.await_args.kwargs["text"])
        async with self.sessions() as db:
            rows = list(await db.scalars(select(Memory).order_by(Memory.id)))
            by_text = dict(zip(provider.await_args_list[0].kwargs["text"], embeddings.embeddings, strict=True))
            self.assertEqual(4, len(rows))
            for row in rows:
                self.assertEqual(by_text[row.summary] if row.user_id == 1 else None, row.embedding)
            self.assertEqual(2, await db.scalar(select(func.count()).select_from(UsageEvent)
                                               .where(UsageEvent.feature == "memory_store_embed")))

    async def test_rekey_embeds_the_stored_summary_not_the_incoming_case_variant(self):
        text = "I prefer Helix."
        await self.say(1, text, fact(text, "editor", "Uses Helix"))
        self.memory.embedding_model = "vectors"
        usage = LLMUsage("memory_store_embed", "vectors", 6, 0, 6, 0)
        provider = self.memory.llm_client.create_embedding = AsyncMock(return_value=EmbeddingResult([[0.1]], usage))
        await self.say(1, text, fact(text, "preferred_editor", "uses helix"))
        provider.assert_awaited_once()
        self.assertEqual(["Uses Helix"], provider.await_args.kwargs["text"])
        async with self.sessions() as db:
            row = (await db.scalars(select(Memory))).one()
            self.assertEqual(("preferred_editor", "Uses Helix", [0.1]), (row.predicate, row.summary, row.embedding))

    async def test_guild_conventions_resolve_by_confirmation_not_popularity_or_author(self):
        for owner, name, guild in [(1, "moon launches", 10), (2, "test flights", 10), (3, "dry runs", 11)]:
            text = f"We call broken deploys {name}."
            await self.say(owner, text, fact(text, "deploy_nickname", name, category="lore"),
                           guild=guild, correction=owner == 2)
        async with self.sessions() as db:
            rows = list(await db.scalars(select(Memory).order_by(Memory.id)))
            self.assertEqual([(1, "active"), (2, "active"), (3, "active")], [(m.user_id, m.status) for m in rows])
            rows[0].times_retrieved += 50
            self.assertFalse(await self.memory.delete_memory(db, 2, rows[0].id))
            await db.commit()
        self.assertEqual(["test flights"], [m.summary for m in (await self.ask(3, "deploy lore")).retrieved_memories])
        self.assertEqual(["dry runs"], [m.summary for m in (await self.ask(3, "deploy lore", guild=11)).retrieved_memories])
        self.assertNotIn("moon launches", (await self.ask(1, "hello")).memory_snapshot_block)

    async def test_lore_search_returns_several_conventions_not_an_unrelated_private_fact(self):
        for author, topic in enumerate(("builds", "releases", "retries"), start=1):
            text = f"We call late {topic} a running joke."
            await self.say(author, text, fact(text, f"late_{topic}", f"Late {topic}", category="lore"))
        async with self.sessions() as db:
            matches = await self.memory.search_memories(
                db, requester_user_id=1, guild_id=10, query="our server lore", visibility_scopes=["lore"],
            )
            self.assertEqual({"Late builds", "Late releases", "Late retries"}, {m.summary for m in matches})
            await self.memory.set_enabled(db, 2, False)
            await db.commit()
        hidden = await self.ask(2, "What's our lore?", mentions=(1,))
        self.assertEqual(([], "", "(none)"), (
            hidden.retrieved_memories, hidden.memory_snapshot_block, hidden.mentioned_user_memories_block,
        ))

    async def test_no_writes_from_other_speakers_weak_claims_or_expiry_downgrades(self):
        message = "Remember my editor for the next 7 days."
        await self.say(1, message, fact(message, "tool", "Editor without a TTL", memory_kind="fact"))
        await self.say(1, "Remember I prefer Vim for the next 7 days.",
                       fact("I prefer Vim", "editor", "Vim", memory_kind="fact"))
        message = "I prefer plain text."
        await self.say(1, message, fact("I prefer tables.", "format", "Tables"),
                       fact(message, "format", "Plain text", confidence=0.7),
                       fact(message, "theme", "Dark mode", contains_sensitive=True),
                       recent="MemberB: I prefer tables.")
        mixed = "I prefer Helix. Our running joke is that deploys never work."
        await self.say(1, mixed, fact(mixed, "editor", "Helix", category="lore"),
                       fact(mixed, "deploys", "Never work", category="lore"))
        await self.say(4, message, fact(message, "format", "Plain text"))
        self.assertEqual(4, self.model.await_count)
        async with self.sessions() as db:
            self.assertEqual(0, await db.scalar(select(func.count()).select_from(Memory)))
            self.assertEqual(4, await db.scalar(select(func.count()).select_from(UsageEvent)))
