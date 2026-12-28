"""Offline conversations through the real background writer, SQLite and foreground context."""
from datetime import timedelta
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
        visibility="lore" if category == "lore" else "private", tags=["server_convention"] if category == "lore" else [],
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

    async def say(self, author, message, *facts, guild=10, recent="", correction=False, public=True):
        self.model.return_value = LLMResult(
            json.dumps({"should_store": True, "contains_sensitive": False, "facts": facts}),
            LLMUsage("memory_extract", "local", 12, 8, 20, 0),
        )
        await self.writer.run(
            user_id=author, guild_id=guild, channel_id=20, source_message_id=100 + self.model.await_count,
            current_message=message, recent_context=recent, correction_context=correction, public_source=public,
        )

    async def ask(self, author, message, *, guild=10, recent="", mentions=()):
        return await prepare_chat_context(
            self.agent.context_builder, self.database, guild_id=guild, user_id=author,
            prompt=message, context_text=recent, include_memories=True, mentioned_user_ids=mentions,
        )

    async def test_response_preferences_are_private_independent_and_correctable(self):
        length = "I prefer brief replies."
        humor = "I like dry humor in your answers."
        depth = "Always give me technical explanations."
        await self.say(1, f"{length} {humor} {depth}",
                       fact(length, "response_length", "Prefers brief replies"),
                       fact(humor, "response_humor", "Likes dry humor in answers"),
                       fact(depth, "response_technical_depth", "Prefers technical explanations"))
        self.model.assert_awaited_once()
        for key in ("response_length", "response_humor", "response_technical_depth"):
            self.assertIn(key, self.model.await_args.kwargs["messages"][0]["content"])

        other = "I prefer detailed answers in this server."
        await self.say(2, other, fact(other, "response_length", "Prefers detailed answers", visibility="guild_shared"))
        await self.say(4, length, fact(length, "response_length", "Prefers brief replies"))
        self.assertEqual(2, self.model.await_count)
        mine = await self.ask(1, "hello", mentions=(2,))
        for phrase in ("brief replies", "dry humor", "technical explanations"):
            self.assertIn(phrase, mine.memory_snapshot_block)
        self.assertNotIn("detailed answers", mine.memory_snapshot_block)
        outsider = await self.ask(3, "replies humor technical answers", mentions=(1, 2))
        self.assertEqual(("", [], "(none)"), (outsider.memory_snapshot_block, outsider.retrieved_memories,
                                              outsider.mentioned_user_memories_block))

        change = "Actually, I prefer longer replies."
        await self.say(1, change, fact(change, "response_length", "Prefers longer replies"), correction=True)
        forget = "I no longer want dry humor in your answers."
        await self.say(1, forget, fact(forget, "response_humor", "", operation="retract"))
        current = await self.ask(1, "hello")
        self.assertIn("longer replies", current.memory_snapshot_block)
        self.assertIn("technical explanations", current.memory_snapshot_block)
        self.assertNotIn("brief replies", current.memory_snapshot_block)
        self.assertNotIn("dry humor", current.memory_snapshot_block)
        self.assertIn("detailed answers", (await self.ask(2, "hello")).memory_snapshot_block)
        async with self.sessions() as db:
            rows = list(await db.scalars(select(Memory).order_by(Memory.id)))
            self.assertEqual(["superseded", "retracted", "active", "active", "active"], [r.status for r in rows])
            self.assertTrue(all(r.visibility == "private" and r.source_excerpt is None for r in rows))
            self.assertEqual(rows[0].id, rows[-1].supersedes_id)
            self.assertIn("corrected", rows[-1].tags)
            self.assertIsNone(await self.memory.set_memory_visibility(
                db, requester_user_id=1, guild_id=10, memory_id=rows[-1].id, visibility="lore",
            ))

    async def test_temporary_style_expires_without_changing_another_author(self):
        text = "Remember for the next 2 days I prefer short answers."
        await self.say(1, text, fact(text, "response_length", "Prefers short answers", ttl_days=2))
        other = "I prefer long answers."
        await self.say(2, other, fact(other, "response_length", "Prefers long answers"))
        async with self.sessions() as db:
            temporary = await db.scalar(select(Memory).where(Memory.user_id == 1))
            self.assertEqual(timedelta(days=2), temporary.expires_at - temporary.valid_from)
            for owner, expected in ((1, []), (2, ["Prefers long answers"])):
                snapshot, hits = await self.memory.recall_for_prompt(
                    db, user_id=owner, guild_id=10, query="answers", include_history=True, now=temporary.expires_at,
                )
                self.assertEqual(expected, [row.summary for row in hits])
                self.assertNotIn("short answers", snapshot.rendered)

    async def test_timed_focus_stays_private_expires_and_cannot_be_clipped_into_a_permanent_fact(self):
        message = "I'm working on the Quartz release for the next 3 days."
        await self.say(1, message, fact(message, "release_focus", "Working on Quartz", category="project",
                                      memory_kind="working", visibility="guild_shared", ttl_days=3))
        mine = await self.ask(1, "what next?")
        self.assertIn("temporary topic", mine.memory_snapshot_block)
        self.assertIn("expires=", mine.memory_snapshot_block)
        elsewhere = await self.ask(1, "Quartz", guild=11)
        self.assertNotIn("Quartz", elsewhere.memory_snapshot_block)
        self.assertFalse(elsewhere.retrieved_memories)
        other = await self.ask(2, "Quartz", mentions=(1,))
        self.assertNotIn("Quartz", other.memory_snapshot_block + other.mentioned_user_memories_block)
        self.assertFalse(other.retrieved_memories)
        await self.say(1, message, fact("I'm working on the Quartz release", "clipped", "Stale Quartz", category="project"))
        async with self.sessions() as db:
            note, = (await db.scalars(select(Memory))).all()
            self.assertEqual(("private", "working", None), (note.visibility, note.memory_kind, note.source_excerpt))
            self.assertEqual(timedelta(days=3), note.expires_at - note.valid_from)
            blocks, matches = await self.memory.recall_for_prompt(
                db, user_id=1, guild_id=10, query="Quartz", include_history=True, now=note.expires_at,
            )
            self.assertEqual(("", []), (blocks.rendered, matches))

    async def test_joke_label_survives_both_prompt_paths(self):
        message = "Our running joke is that the printer eats quarterly reports."
        await self.say(1, message, fact(message, "printer_myth", "The printer eats quarterly reports", category="lore", tags=["inside_joke"]))
        self.assertIn("inside joke, not a fact", (await self.ask(2, "hi")).memory_snapshot_block)
        self.assertIn("inside joke, not a fact", (await self.ask(2, "printer")).memories_block)
        elsewhere = await self.ask(2, "printer", guild=11)
        self.assertFalse(elsewhere.retrieved_memories)
        self.assertNotIn("printer", elsewhere.memory_snapshot_block)

    async def test_style_cannot_borrow_clipped_or_other_speaker_evidence_even_on_feedback(self):
        for message, evidence in (
            ("I prefer short answers for this question only.", "I prefer short answers"),
            ("MemberB said: I like technical explanations.", "I like technical explanations."),
            ("I prefer plain text.", "I like dry humor in answers."),
        ):
            await self.say(1, message, fact(evidence, "response_length", "Unsubstantiated style"),
                           recent="MemberB: I like dry humor in answers.", correction=True)
        async with self.sessions() as db:
            self.assertEqual(0, await db.scalar(select(func.count()).select_from(Memory)))

    async def test_model_cannot_publish_private_channel_content_as_shared_data(self):
        lore, setting = "We call releases daybreak.", "Include AMD."
        await self.say(1, f"{lore} {setting}",
                       fact(lore, "release_name", "Daybreak", category="lore"),
                       fact(setting, "shared_market_report_ticker", "AMD", visibility="guild_shared",
                            ticker_symbols=["AMD"]), public=False)
        async with self.sessions() as db:
            self.assertEqual(0, await db.scalar(select(func.count()).select_from(Memory)))

    async def test_private_preference_in_another_language_uses_the_same_typed_operation(self):
        text = "Respuestas breves, por favor."
        await self.say(1, text, fact(text, "response_length", "Prefers brief answers"))
        self.assertIn("Prefers brief answers", (await self.ask(1, "hola")).memory_snapshot_block)
        removed = "Ya no."
        await self.say(1, removed, fact(removed, "response_length", "", operation="retract"))
        self.assertNotIn("Prefers brief answers", (await self.ask(1, "hola")).memory_snapshot_block)

    async def test_style_corrections_handle_explicit_time_limits_and_retraction(self):
        text = "For the next 3 days, keep your replies brief."
        await self.say(1, text, fact(text, "response_length", "Prefers brief replies", ttl_days=3))
        permanent = "I prefer long replies."
        await self.say(1, permanent, fact(permanent, "response_length", "Prefers long replies"), correction=True)
        await self.say(2, text, fact(text, "response_length", "Prefers brief replies", ttl_days=3))
        retract = "Forget my preference for brief replies."
        await self.say(2, retract, fact(retract, "response_length", "", operation="retract"))
        async with self.sessions() as db:
            rows = list(await db.scalars(select(Memory).order_by(Memory.id)))
            self.assertEqual([(1, "superseded"), (1, "active"), (2, "retracted")],
                             [(row.user_id, row.status) for row in rows])
            self.assertEqual(timedelta(days=3), rows[0].expires_at - rows[0].valid_from)
            self.assertIsNone(rows[1].expires_at)
            self.assertEqual(rows[0].id, rows[1].supersedes_id)

    async def test_style_duration_is_scoped_to_its_own_evidence(self):
        length = "I prefer brief replies."
        humor = "For the next 3 days, keep your answers serious."
        await self.say(1, f"{length} {humor}",
                       fact(length, "response_length", "Prefers brief replies"),
                       fact(humor, "response_humor", "Prefers serious answers", ttl_days=3))
        async with self.sessions() as db:
            rows = {row.predicate: row for row in await db.scalars(select(Memory))}
            self.assertIsNone(rows["response_length"].expires_at)
            expires = rows["response_humor"].expires_at
            self.assertIsNotNone(expires)
            snapshot, _ = await self.memory.recall_for_prompt(db, user_id=1, guild_id=10, query="", now=expires)
            self.assertIn("brief replies", snapshot.user)
            self.assertNotIn("serious answers", snapshot.user)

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
        query = "What editor did I use before?"
        history = await self.ask(1, query)
        self.assertNotIn("Helix", history.memories_block + history.memory_snapshot_block)
        async with self.sessions() as db:
            active = await self.memory.search_memories(db, requester_user_id=1, guild_id=10, query=query)
            self.assertEqual(["Zed"], [row.summary for row in active])
            past = await self.memory.search_memories(
                db, requester_user_id=1, guild_id=10, query="editor", include_history=True,
            )
            self.assertIn(("Helix", "superseded"), [(r.summary, r.status) for r in past])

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
        await self.say(1, message, fact(message, "tool", "Editor without a TTL", memory_kind="working"))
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
