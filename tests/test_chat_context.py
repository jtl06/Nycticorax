from contextlib import nullcontext
from unittest.mock import AsyncMock, patch
from nycti.chat.context_session import prepare_chat_context
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest

from nycti.chat.context import (
    ChatContextBuilder,
    build_related_memory_query,
    build_user_prompt,
    format_channel_alias_block,
    format_member_alias_block,
    format_memories_block,
    format_market_watchlist_block,
    format_personal_profile_block,
    format_related_memories_block,
    select_related_memory_user_ids,
    required_watchlist_symbols_for_request,
    should_include_channel_aliases_for_prompt,
    should_include_datetime_for_prompt,
    should_retrieve_memories_for_prompt,
)
from nycti.procedures.service import ProcedureMatch


def _prompt_kwargs(**overrides):
    kwargs = dict(
        user_name="MemberC", user_id=123, user_global_name="matthew", owner_context="",
        current_datetime_text="2026-03-19 19:00:00 PDT", prompt="", context_block="",
        extended_context_block="", image_context_block="", vision_context_block="",
        personal_profile_block="", memories_block="", channel_alias_block="",
        member_alias_block="", mentioned_user_memories_block="",
    )
    kwargs.update(overrides)
    return kwargs


class ChatContextTests(unittest.TestCase):
    def test_empty_blocks_use_placeholders(self) -> None:
        cases = [
            ("memories", lambda: format_memories_block([]), "(none)"),
            ("channel_aliases", lambda: format_channel_alias_block([]), "(none configured)"),
            ("member_aliases", lambda: format_member_alias_block([]), "(none matched)"),
            ("whitespace_personal_profile", lambda: format_personal_profile_block("  "), "(none)"),
        ]
        for name, render, expected in cases:
            with self.subTest(name):
                self.assertEqual(render(), expected)

    def test_format_memories_block_labels_private_and_guild_ownership(self) -> None:
        rendered = format_memories_block(
            [
                type(
                    "Memory",
                    (),
                    {
                        "user_id": 1,
                        "visibility": "private",
                        "category": "preference",
                        "summary": "Prefers short answers",
                    },
                )(),
                type(
                    "Memory",
                    (),
                    {
                        "user_id": 2,
                        "visibility": "lore",
                        "category": "lore",
                        "summary": "Calls failed deploys moon launches",
                    },
                )(),
            ]
        )

        self.assertIn("[private; fact; preference] Prefers short answers", rendered)
        self.assertIn("[lore; owner_user_id=2; fact; lore]", rendered)

    def test_format_related_memories_block_groups_by_user_id(self) -> None:
        rendered = format_related_memories_block(
            {
                456: [
                    type("Memory", (), {"category": "preference", "summary": "Prefers ranked."})(),
                    type("Memory", (), {"category": "plan", "summary": "Is working on a build."})(),
                    type("Memory", (), {"category": "extra", "summary": "Should be capped."})(),
                ]
            }
        )
        self.assertIn("user_id=456 [fact; preference] Prefers ranked.", rendered)
        self.assertIn("user_id=456 [fact; plan] Is working on a build.", rendered)
        self.assertIn("user_id=456 [fact; extra] Should be capped.", rendered)

    def test_select_related_memory_user_ids(self) -> None:
        cases = [
            ("uses_mentions_aliases_and_identities", lambda: dict(
                mentioned_user_ids=[789],
                member_aliases=[type("Alias", (), {"user_id": 456})()],
                member_identities=[type("Identity", (), {"user_id": 654})()],
            ), [789, 456, 654]),
            ("ignores_unstructured_text", lambda: dict(mentioned_user_ids=[], member_aliases=[]), []),
        ]
        for name, build, expected in cases:
            with self.subTest(name):
                self.assertEqual(expected, select_related_memory_user_ids(current_user_id=123, **build()))

    def test_build_related_memory_query_includes_alias_user_id_mapping(self) -> None:
        rendered = build_related_memory_query(
            prompt="what about MemberB",
            member_aliases=[type("Alias", (), {"alias": "MemberB", "user_id": 456})()],
        )
        self.assertIn("MemberB=user_id=456", rendered)

    def test_should_include_channel_aliases_only_for_cross_channel_send_requests(self) -> None:
        for prompt, expected in [
            ("post this in alerts: deploy is live", True),
            ("can you send a note to the channel?", True),
            ("remind me tomorrow to check alerts", False),
            ("what happened in chat earlier?", False),
            ("tell him the truth and say hello to MemberC", False),
        ]:
            with self.subTest(prompt=prompt):
                self.assertEqual(
                    expected, bool(should_include_channel_aliases_for_prompt(prompt=prompt, context_text=""))
                )

    def test_build_user_prompt_keeps_context_but_not_duplicate_tool_instructions(self) -> None:
        rendered = build_user_prompt(
            user_name="MemberC",
            user_id=123,
            user_global_name="matthew",
            owner_context="Current user is the configured bot owner/admin.",
            current_datetime_text="2026-03-19 19:00:00 PDT",
            prompt="verify the latest nvda earnings",
            context_block="(no recent context)",
            extended_context_block="- older context summary",
            image_context_block="- image 1: recent context from MemberA",
            vision_context_block="image 1 shows a person next to a car",
            personal_profile_block="- likes direct answers",
            memories_block="- [private; preference] Prefers direct answers",
            channel_alias_block="(none configured)",
            member_alias_block="- MemberB: <@456> (user_id=456; server alias; plays ranked)",
            mentioned_user_memories_block="- user_id=456 [fact; preference] Likes ranked.",
            memory_snapshot_block=(
                "User memory:\n- [fact; preference] Prefers direct answers\n\n"
                "Server memory:\n- [lore; lore; owner_user_id=456] Calls deploys moon launches"
            ),
            market_watchlist_block=(
                "Personal: NVDA, AMD, SNDK\n"
                "Shared market-report defaults: MU, INTC"
            ),
            procedure_memory_block=(
                "Task: Compare current company results\n"
                "1. Fetch official reports\n"
                "2. Compare equivalent metrics\n"
                "Tools: web, url_extract"
            ),
        )
        self.assertIn("Owner/admin context:\nCurrent user is the configured bot owner/admin.", rendered)
        self.assertIn("Current request:\nverify the latest nvda earnings", rendered)
        self.assertIn("Calling user's short personal profile:\n- likes direct answers", rendered)
        self.assertIn(
            "Relevant Discord members and aliases:\n"
            "- MemberB: <@456> (user_id=456; server alias; plays ranked)",
            rendered,
        )
        self.assertIn("copying that member's exact `<@...>` token", rendered)
        self.assertIn("This is not a DM or `send_msg` action.", rendered)
        self.assertIn("Relevant memories for mentioned users:\n- user_id=456 [fact; preference] Likes ranked.", rendered)
        self.assertIn("Treat the short personal profile as optional background", rendered)
        self.assertIn("Core memory snapshot:\nUser memory:", rendered)
        self.assertIn("compact warm cache", rendered)
        self.assertIn("Active market watchlist:\nPersonal: NVDA, AMD, SNDK", rendered)
        self.assertIn("canonical typed state", rendered)
        self.assertIn("Do not merely correct the spelling", rendered)
        self.assertIn("Relevant learned tool procedure:", rendered)
        self.assertIn("A learned procedure is a fallible method", rendered)
        self.assertIn("never reuse facts, names, values, or conclusions", rendered)
        self.assertIn("Memory entries labeled `private` belong to the current user", rendered)
        self.assertIn("do not attribute them to the current user", rendered)
        self.assertNotIn("use `channel_ctx` instead of guessing", rendered)
        self.assertNotIn("Available tools:", rendered)
        self.assertNotIn("`quote(symbol)`", rendered)
        self.assertNotIn("The provided local date/time is authoritative.", rendered)
        self.assertIn("Extended channel context:\n- older context summary", rendered)
        self.assertIn("Treat returned older context as lower-priority background.", rendered)
        self.assertNotIn("Use `channel_ctx` only", rendered)
        self.assertIn("Do not paste transcripts or exhaustive message lists", rendered)
        self.assertIn("Included image context:\n- image 1: recent context from MemberA", rendered)
        self.assertIn("Image analysis:\nimage 1 shows a person next to a car", rendered)
        self.assertNotIn("The user included `use search`", rendered)
        self.assertNotIn("Prefer one strong search/query first", rendered)

    def test_build_user_prompt_preserves_context_url_and_speaker_perspective(self) -> None:
        rendered = build_user_prompt(**_prompt_kwargs(
            user_name="MemberA",
            user_global_name="MemberA",
            current_datetime_text="Friday, July 24, 2026",
            prompt="tell MemberC that i knew",
            context_block="MemberC: summarize https://example.com/live-event",
            member_alias_block="- MemberC: <@456> (user_id=456)",
        ))

        self.assertIn("treat that URL as a supplied input", rendered)
        self.assertIn("rewrite ambiguous first-person pronouns", rendered)
        self.assertIn("caller's displayed name", rendered)

    def test_build_user_prompt_omits_empty_placeholder_sections(self) -> None:
        rendered = build_user_prompt(**_prompt_kwargs(
            owner_context="Current user is not the configured bot owner/admin.",
            prompt="what do you think?",
            context_block="(no recent context)",
            extended_context_block="(not requested yet; use `channel_ctx` if older Discord context is needed)",
            image_context_block="(no included images)",
            vision_context_block="(no image analysis)",
            personal_profile_block="(none)",
            memories_block="(none)",
            channel_alias_block="(none configured)",
            member_alias_block="(none matched)",
            mentioned_user_memories_block="(none)",
        ))

        self.assertIn("Current request:\nwhat do you think?", rendered)
        self.assertNotIn("Recent channel context:", rendered)
        self.assertNotIn("Extended channel context:", rendered)
        self.assertNotIn("Included image context:", rendered)
        self.assertNotIn("Image analysis:", rendered)
        self.assertNotIn("Calling user's short personal profile:", rendered)
        self.assertNotIn("Relevant long-term memories:", rendered)
        self.assertNotIn("Known channel aliases:", rendered)
        self.assertNotIn("Relevant Discord members and aliases:", rendered)
        self.assertNotIn("Relevant memories for mentioned users:", rendered)
        self.assertNotIn("If the current request includes image attachments", rendered)
        self.assertNotIn("When asked to summarize chat or channel history", rendered)
        self.assertNotIn("Treat the short personal profile", rendered)

    def test_market_watchlist_format_and_complete_request_selection(self) -> None:
        watchlist = SimpleNamespace(
            personal=("NVDA", "AMD", "NVDA"),
            shared=("MU", "SNDK"),
        )

        rendered = format_market_watchlist_block(watchlist)

        self.assertEqual(
            "Default quote basket: NVDA, AMD, MU, SNDK\nPersonal: NVDA, AMD\nShared market-report defaults: MU, SNDK",
            rendered,
        )
        self.assertEqual(
            ("NVDA", "AMD", "MU", "SNDK"),
            required_watchlist_symbols_for_request(
                "hows stock i care",
                watchlist.symbols if hasattr(watchlist, "symbols") else ("NVDA", "AMD", "MU", "SNDK"),
            ),
        )
        self.assertEqual(
            (),
            required_watchlist_symbols_for_request("NVDA price?", ("NVDA", "AMD")),
        )

    def test_datetime_context_is_gated_by_request_relevance(self) -> None:
        for prompt, expected in [
            ("tell me a joke", False),
            ("what is NVDA trading at now?", True),
            ("remind me tomorrow", True),
        ]:
            with self.subTest(prompt=prompt):
                self.assertEqual(expected, bool(should_include_datetime_for_prompt(prompt)))

    def test_memory_retrieval_is_gated_by_personal_relevance(self) -> None:
        for prompt, expected in [
            ("what is the capital of France?", False),
            ("what keyboard should I get for my setup?", True),
            ("How are NVDA earnings looking?", True),
            ("check $amd", True),
        ]:
            with self.subTest(prompt=prompt):
                self.assertEqual(expected, bool(should_retrieve_memories_for_prompt(prompt=prompt, context_text="")))


class _FakeMemoryService:
    embedding_model = None

    async def get_prompt_settings(self, session, user_id):
        return SimpleNamespace(timezone_name="UTC", memory_enabled=False, personal_profile_md="")


class _FakeChannelAliasService:
    def __init__(self) -> None:
        self.list_calls = 0

    async def list_aliases(self, session, *, guild_id: int):  # type: ignore[no-untyped-def]
        self.list_calls += 1
        return [type("Alias", (), {"alias": "alerts", "channel_id": 123})()]


class _FakeMemberAliasService:
    async def list_matching_references(self, session, **kwargs):
        return [], await self.list_matching_identities(session, **kwargs)

    async def list_matching_identities(self, session, *, guild_id: int, text: str):  # type: ignore[no-untyped-def]
        return []


class _MatchingMemberAliasService(_FakeMemberAliasService):
    async def list_matching_identities(self, session, *, guild_id: int, text: str):  # type: ignore[no-untyped-def]
        if "MemberA" not in text:
            return []
        return [
            type(
                "Identity",
                (),
                {
                    "user_id": 987,
                    "display_name": "MemberA",
                    "global_name": "MemberA.global",
                    "username": "MemberA_user",
                },
            )()
        ]


class _TrackingMemoryService:
    embedding_model = "fixture"

    def __init__(self) -> None:
        self.retriever = type(
            "Retriever",
            (),
            {"settings": type("Settings", (), {"memory_retrieval_limit": 8})()},
        )()
        self.timezone_calls = 0
        self.profile_calls = 0
        self.embedding_calls = 0
        self.embedding_usage_records = 0
        self.own_embeddings: list[object] = []
        self.own_limits: list[int | None] = []
        self.related_embeddings: list[object] = []
        self.embedding = [1.0, 0.5]

    async def get_prompt_settings(self, session, user_id):
        self.timezone_calls += 1
        self.profile_calls += 1
        return SimpleNamespace(timezone_name="UTC", memory_enabled=True, personal_profile_md="- likes keyboards")

    async def is_enabled(self, session, user_id):
        return True

    async def get_enabled_user_ids(self, session, *, user_ids):
        return tuple(user_ids)

    async def record_retrieval_query_embedding_usage(self, session, **kwargs):
        self.embedding_usage_records += 1

    async def get_memory_snapshot_blocks(self, session, *, user_id: int, guild_id: int, memory_enabled: bool):  # type: ignore[no-untyped-def]
        return SimpleNamespace(
            rendered="User memory:\n- [fact; preference] Likes concise answers",
            source_count=1,
        )

    async def get_active_market_watchlist(self, session, **kwargs):  # type: ignore[no-untyped-def]
        return SimpleNamespace(
            personal=("NVDA", "AMD"),
            shared=("MU",),
            symbols=("NVDA", "AMD", "MU"),
        )

    async def generate_retrieval_query_embedding(self, **kwargs):  # type: ignore[no-untyped-def]
        self.embedding_calls += 1
        return SimpleNamespace(embedding=self.embedding)

    async def retrieve_relevant(self, session, **kwargs):  # type: ignore[no-untyped-def]
        self.own_embeddings.append(kwargs["query_embedding"])
        self.own_limits.append(kwargs.get("limit"))
        return []

    async def retrieve_relevant_for_users(self, session, **kwargs):  # type: ignore[no-untyped-def]
        self.related_embeddings.append(kwargs["query_embedding"])
        return {}


class _LexicalHitMemoryService(_TrackingMemoryService):
    async def retrieve_relevant(self, session, **kwargs):  # type: ignore[no-untyped-def]
        self.own_embeddings.append(kwargs["query_embedding"])
        self.own_limits.append(kwargs.get("limit"))
        return [type("Memory", (), {"category": "preference", "summary": "likes keyboards"})()]


class _UnavailableEmbeddingMemoryService(_LexicalHitMemoryService):
    async def generate_retrieval_query_embedding(self, **kwargs):
        self.embedding_calls += 1
        return None


class _RelatedHybridMemoryService(_TrackingMemoryService):
    lexical_memory = type(
        "Memory",
        (),
        {"category": "preference", "summary": "user 789 likes keyboards"},
    )()
    semantic_memory = type(
        "Memory",
        (),
        {"category": "project", "summary": "user 790 is building an ergonomic setup"},
    )()

    async def retrieve_relevant_for_users(self, session, **kwargs):
        query_embedding = kwargs["query_embedding"]
        self.related_embeddings.append(query_embedding)
        if query_embedding is None:
            return {789: [self.lexical_memory], 790: []}
        return {789: [self.lexical_memory], 790: [self.semantic_memory]}


class _DisabledRelatedMemoryService(_TrackingMemoryService):
    def __init__(self) -> None:
        super().__init__()
        self.enabled_user_lookups: list[tuple[int, ...]] = []

    async def get_enabled_user_ids(self, session, *, user_ids):  # type: ignore[no-untyped-def]
        self.enabled_user_lookups.append(tuple(user_ids))
        return ()


class _FakeProcedureMemoryService:
    async def retrieve(self, session, *, guild_id: int, query: str, limit: int):  # type: ignore[no-untyped-def]
        return [
            ProcedureMatch(
                procedure_id=17,
                task_pattern="Compare current company results with official evidence",
                steps=("Fetch official reports", "Compare equivalent metrics"),
                tool_names=("web", "url_extract"),
                success_count=3,
                failure_count=0,
                confidence=0.84,
                score=0.72,
            )
        ]


class ChatContextBuilderTests(unittest.IsolatedAsyncioTestCase):
    async def _prepare(self, memory_service, prompt, *, channel_alias_service=None,
                       member_alias_service=None, procedure_memory_service=None, include_memories=True, **options):
        builder = ChatContextBuilder(
            memory_service=memory_service,
            channel_alias_service=channel_alias_service or _FakeChannelAliasService(),
            member_alias_service=member_alias_service or _FakeMemberAliasService(),
            procedure_memory_service=procedure_memory_service,
        )
        database = SimpleNamespace(session=lambda: nullcontext(SimpleNamespace(commit=AsyncMock())))
        return await prepare_chat_context(
            builder, database, guild_id=123, user_id=456, prompt=prompt, context_text="",
            include_memories=include_memories, **options,
        )

    async def test_prepare_records_context_subphase_timings(self) -> None:
        timings: dict[str, int] = {}

        await self._prepare(_TrackingMemoryService(), "what should I get for my setup?", timing_metrics=timings)

        expected = {
            "ctx_tz_ms", "ctx_mem_flag_ms", "ctx_profile_ms", "ctx_snapshot_ms", "ctx_watchlist_ms",
            "ctx_member_alias_ms", "ctx_member_ids_ms", "ctx_embed_ms", "ctx_mem_query_ms",
            "ctx_prepare_format_ms", "ctx_prepare_ms",
        }
        self.assertTrue(expected <= timings.keys())
        self.assertTrue(all(timings[key] >= 0 for key in expected))

    async def test_prepare_maps_matching_observed_member_to_discord_mention(self) -> None:
        prepared = await self._prepare(
            _FakeMemoryService(),
            "Tell MemberA the build is ready.",
            member_alias_service=_MatchingMemberAliasService(),
            include_memories=False,
        )

        self.assertIn("- MemberA: <@987> (user_id=987", prepared.member_alias_block)
        self.assertIn("also MemberA.global, MemberA_user", prepared.member_alias_block)

    async def test_prepare_channel_alias_lookup_follows_send_hint(self) -> None:
        cases = [
            ("no_send_hint_skips_lookup", "remind me tomorrow to check deploy", 0, "(none configured)"),
            ("send_hint_includes_aliases", "post deploy is live in alerts", 1, "alerts: channel_id=123"),
        ]
        for name, prompt, expected_calls, expected_block in cases:
            with self.subTest(name):
                channel_alias_service = _FakeChannelAliasService()
                prepared = await self._prepare(
                    _FakeMemoryService(), prompt,
                    channel_alias_service=channel_alias_service, include_memories=False,
                )

                self.assertEqual(channel_alias_service.list_calls, expected_calls)
                if expected_calls:
                    self.assertIn(expected_block, prepared.channel_alias_block)
                else:
                    self.assertEqual(prepared.channel_alias_block, expected_block)

    async def test_prepare_includes_profile_and_cheap_lexical_memory_on_every_enabled_turn(
        self,
    ) -> None:
        memory_service = _TrackingMemoryService()
        prepared = await self._prepare(
            memory_service,
            "what is the capital of France?",
            now=datetime(2026, 7, 10, 15, 0, tzinfo=timezone.utc),
        )

        self.assertEqual("Friday, July 10, 2026", prepared.current_datetime_text)
        self.assertEqual(1, memory_service.timezone_calls)
        self.assertEqual(1, memory_service.profile_calls)
        self.assertEqual(0, memory_service.embedding_calls)
        self.assertEqual([None], memory_service.own_embeddings)
        self.assertEqual([2], memory_service.own_limits)
        self.assertIn("likes keyboards", prepared.personal_profile_block)
        self.assertIn("Likes concise answers", prepared.memory_snapshot_block)
        self.assertEqual(1, prepared.memory_snapshot_source_count)
        self.assertEqual(("NVDA", "AMD", "MU"), prepared.market_watchlist_symbols)
        self.assertIn("Personal: NVDA, AMD", prepared.market_watchlist_block)

    async def test_prepare_own_memory_embedding_and_budget(self) -> None:
        keyboard = "what keyboard should I get for my setup?"
        cases = [
            # name, service class, prompt, embedding calls, own embeddings ("emb" = hybrid), limits, memories_block
            ("ticker_prefetch_skips_embedding", _TrackingMemoryService, "How are NVDA earnings looking?",
             0, [None], None, None),
            ("explicit_recall_expands_budget", _TrackingMemoryService, "What do you remember about my projects?",
             None, None, [8], None),
            ("lexical_hit_still_uses_hybrid_embedding", _LexicalHitMemoryService, keyboard,
             1, ["emb"], None, "likes keyboards"),
            ("unavailable_embedding_falls_back_to_lexical", _UnavailableEmbeddingMemoryService, keyboard,
             1, [None], None, "likes keyboards"),
        ]
        for name, service_cls, prompt, calls, own_embeddings, limits, memories in cases:
            with self.subTest(name):
                memory_service = service_cls()
                prepared = await self._prepare(memory_service, prompt)

                if calls is not None:
                    self.assertEqual(calls, memory_service.embedding_calls)
                if own_embeddings is not None:
                    expected = [memory_service.embedding if e == "emb" else e for e in own_embeddings]
                    self.assertEqual(expected, memory_service.own_embeddings)
                if limits is not None:
                    self.assertEqual(limits, memory_service.own_limits)
                if memories is not None:
                    self.assertIn(memories, prepared.memories_block)

    async def test_prepare_skips_related_embedding_when_not_needed(self) -> None:
        cases = [
            ("memories_excluded", _TrackingMemoryService, "what should user_id=789 get?",
             {"include_memories": False, "mentioned_user_ids": [789]}, None),
            ("related_users_disabled", _DisabledRelatedMemoryService, "explain photosynthesis",
             {"mentioned_user_ids": [999]}, [(999,)]),
        ]
        for name, service_cls, prompt, options, lookups in cases:
            with self.subTest(name):
                memory_service = service_cls()
                await self._prepare(memory_service, prompt, **options)

                if lookups is not None:
                    self.assertEqual(lookups, memory_service.enabled_user_lookups)
                self.assertEqual(0, memory_service.embedding_calls)
                self.assertEqual([], memory_service.related_embeddings)

    async def test_personal_recall_resolves_member_aliases_once(self):
        refs = _FakeMemberAliasService()
        refs.list_matching_references = AsyncMock(return_value=([], []))
        memory = _TrackingMemoryService()
        await self._prepare(memory, "what keyboard should I get for my setup?", member_alias_service=refs)
        refs.list_matching_references.assert_awaited_once()
        self.assertEqual(memory.embedding_calls, 1)

    async def test_lexical_only_context_skips_embedding_preflight(self):
        memory = _TrackingMemoryService()
        memory.embedding_model = None
        memory.is_enabled = AsyncMock()
        await self._prepare(memory, "what keyboard should I get for my setup?")
        memory.is_enabled.assert_not_awaited()
        self.assertEqual(memory.embedding_calls, 0)
        self.assertEqual(memory.own_embeddings, [None])

    async def test_related_opt_out_during_embedding_drops_access_but_accounts_for_usage(self):
        memory = _TrackingMemoryService()
        memory.get_enabled_user_ids = AsyncMock(side_effect=[(789,), ()])
        await self._prepare(memory, "explain photosynthesis", mentioned_user_ids=iter([789]))
        self.assertEqual(memory.embedding_calls, 1)
        self.assertEqual(memory.embedding_usage_records, 1)
        self.assertEqual(memory.get_enabled_user_ids.await_count, 2)
        self.assertEqual(memory.related_embeddings, [])

    async def test_prepare_reuses_one_hybrid_embedding_for_caller_and_related_users(self) -> None:
        memory_service = _TrackingMemoryService()
        await self._prepare(
            memory_service,
            "what should I get for my setup with user_id=789?",
            mentioned_user_ids=[789],
        )

        self.assertEqual(1, memory_service.embedding_calls)
        self.assertEqual([memory_service.embedding], memory_service.own_embeddings)
        self.assertEqual([memory_service.embedding], memory_service.related_embeddings)

    async def test_prepare_accounts_once_for_prefetched_embedding(self) -> None:
        memory_service = _TrackingMemoryService()
        timings = {}
        with (
            patch("nycti.chat.context_session.elapsed_ms", return_value=37),
            patch("nycti.chat.context.elapsed_ms", return_value=5),
        ):
            prepared = await self._prepare(memory_service, "what keyboard should I get for my setup?", timing_metrics=timings)
        self.assertEqual(37, timings["ctx_embed_ms"])
        self.assertEqual(42, prepared.memory_retrieval_ms)
        self.assertEqual(prepared.memory_retrieval_ms, timings["memory_retrieval_ms"])
        self.assertEqual(1, memory_service.embedding_calls)
        self.assertEqual(1, memory_service.embedding_usage_records)
        self.assertEqual([memory_service.embedding], memory_service.own_embeddings)
        self.assertIn("likes keyboards", prepared.personal_profile_block)
        self.assertIn("ctx_settings_ms", timings)
        self.assertIn("ctx_embed_wait_ms", timings)

    async def test_prepare_includes_one_relevant_procedure(self) -> None:
        timings: dict[str, int] = {}

        prepared = await self._prepare(
            _TrackingMemoryService(),
            "Compare the latest earnings.",
            procedure_memory_service=_FakeProcedureMemoryService(),
            include_memories=False,
            timing_metrics=timings,
        )

        self.assertEqual((17,), prepared.procedure_memory_ids)
        self.assertIn("Fetch official reports", prepared.procedure_memory_block)
        self.assertIn("ctx_procedure_ms", timings)

    async def test_related_lexical_hit_does_not_block_another_users_semantic_match(self) -> None:
        memory_service = _RelatedHybridMemoryService()
        prepared = await self._prepare(
            memory_service,
            "what should I get for my setup with user_id=789 and user_id=790?",
            mentioned_user_ids=[789, 790],
        )

        self.assertEqual(1, memory_service.embedding_calls)
        self.assertEqual([memory_service.embedding], memory_service.related_embeddings)
        self.assertIn("user_id=789 [fact; preference] user 789 likes keyboards", prepared.mentioned_user_memories_block)
        self.assertIn(
            "user_id=790 [fact; project] user 790 is building an ergonomic setup",
            prepared.mentioned_user_memories_block,
        )


if __name__ == "__main__":
    unittest.main()
