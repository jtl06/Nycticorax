from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from nycti.memory.snapshots import (
    GUILD_SNAPSHOT_SCOPE,
    USER_SNAPSHOT_SCOPE,
    build_memory_snapshot,
    memory_snapshot_score,
    prompt_snapshot,
)


NOW = datetime(2026, 8, 7, 12, 0, tzinfo=timezone.utc)


def _memory(memory_id: int, summary: str, **overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": memory_id,
        "user_id": 1,
        "visibility": "private",
        "category": "preference",
        "memory_kind": "fact",
        "status": "active",
        "valid_from": None,
        "predicate": None,
        "summary": summary,
        "source_memory_ids": None,
        "confidence": 0.9,
        "reinforcement_count": 1,
        "times_retrieved": 0,
        "last_confirmed_at": NOW,
        "last_retrieved_at": None,
        "updated_at": NOW,
        "created_at": NOW,
        "expires_at": None,
        "valid_until": None,
        "tags": [],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class MemorySnapshotPolicyTests(unittest.TestCase):
    def test_legacy_private_spellings_never_become_server_memory(self):
        for spelling in ("private", "PRIVATE", " PRIVATE "):
            with self.subTest(spelling=spelling):
                memory = _memory(1, "Private preference", visibility=spelling, guild_id=10)
                for viewer in (1, 2):
                    blocks = prompt_snapshot([memory], user_id=viewer, guild_id=10, now=NOW,
                                             user_max_chars=500, guild_max_chars=500)
                    self.assertFalse(blocks.guild)
                    self.assertEqual(viewer == 1, "Private preference" in blocks.user)

    def test_reinforced_retrieved_fact_outranks_weak_recent_chatter(self) -> None:
        durable = _memory(
            1,
            "Uses Helix for Python projects",
            reinforcement_count=5,
            times_retrieved=8,
            last_confirmed_at=NOW - timedelta(days=90),
            updated_at=NOW - timedelta(days=90),
        )
        weak = _memory(
            2,
            "Mentioned a one-off lunch choice",
            memory_kind="episode",
            category="other",
            confidence=0.55,
        )

        self.assertGreater(
            memory_snapshot_score(durable, now=NOW),
            memory_snapshot_score(weak, now=NOW),
        )

    def test_compaction_evicts_only_from_bounded_view(self) -> None:
        memories = [
            _memory(index, f"Durable preference number {index}", reinforcement_count=6 - index)
            for index in range(1, 6)
        ]

        built = build_memory_snapshot(
            memories,
            scope_type=USER_SNAPSHOT_SCOPE,
            max_chars=105,
            now=NOW,
        )

        self.assertLess(len(built.source_memory_ids), len(memories))
        self.assertLessEqual(len(built.content_md), 105)
        self.assertEqual(5, len(memories))

    def test_valid_summary_replaces_covered_source_bullets(self) -> None:
        sources = [
            _memory(1, "Builds Nycti"),
            _memory(2, "Uses Python"),
        ]
        summary = _memory(
            3,
            "Builds Nycti in Python",
            memory_kind="summary",
            category="project",
            source_memory_ids=[1, 2],
        )

        built = build_memory_snapshot(
            [*sources, summary],
            scope_type=USER_SNAPSHOT_SCOPE,
            max_chars=500,
            now=NOW,
        )

        self.assertIn("Builds Nycti in Python", built.content_md)
        self.assertNotIn("] Builds Nycti\n", built.content_md)
        self.assertEqual({1, 2, 3}, set(built.source_memory_ids))

    def test_invalid_or_oversized_summaries_do_not_hide_source_facts(self) -> None:
        summary = _memory(3, "Old overview " * 20, memory_kind="summary", source_memory_ids=[1, 2])
        first = _memory(1, "Loves apples")
        for changes in ({"status": "retracted"}, {"user_id": 99}, {"expires_at": NOW}):
            built = build_memory_snapshot(
                [summary, first, _memory(2, "Obsolete", **changes)],
                scope_type=USER_SNAPSHOT_SCOPE, max_chars=1000, now=NOW,
            )
            self.assertNotIn("Old overview", built.content_md)
            self.assertIn("Loves apples", built.content_md)
        built = build_memory_snapshot(
            [summary, first, _memory(2, "Second fact")],
            scope_type=USER_SNAPSHOT_SCOPE, max_chars=130, now=NOW,
        )
        self.assertEqual({1, 2}, set(built.source_memory_ids))

    def test_a_new_project_does_not_need_repetition_to_be_useful(self):
        built = build_memory_snapshot(
            [_memory(1, "Building a compiler", category="project")],
            scope_type=USER_SNAPSHOT_SCOPE, max_chars=500, now=NOW,
        )
        self.assertEqual((1,), built.source_memory_ids)

    def test_newest_decision_is_warm_for_a_week_from_confirmation_not_retrieval(self):
        notes = [_memory(i, f"Selected tool {i}", category="project", memory_kind="episode",
                         last_confirmed_at=NOW - timedelta(days=i), last_retrieved_at=NOW)
                 for i in (2, 1, 8)]
        recent = build_memory_snapshot(notes, scope_type=USER_SNAPSHOT_SCOPE, max_chars=500, now=NOW)
        self.assertEqual((1,), recent.source_memory_ids)
        self.assertIn("decision; confirmed=2026-08-06", recent.content_md)
        later = build_memory_snapshot(notes, scope_type=USER_SNAPSHOT_SCOPE, max_chars=500, now=NOW+timedelta(days=7))
        self.assertEqual((), later.source_memory_ids)
        shared = build_memory_snapshot(notes, scope_type=GUILD_SNAPSHOT_SCOPE, max_chars=500, now=NOW)
        self.assertFalse(shared.source_memory_ids)

    def test_core_snapshot_excludes_unreinforced_plans_and_typed_watchlists(self) -> None:
        plan = _memory(1, "Interview tomorrow", category="plan")
        ticker = _memory(
            2,
            "Follows NVDA",
            predicate="stock_ticker_interest_nvda",
        )
        corrected_lore = _memory(
            3,
            "MemberA says suxx2succ",
            visibility="lore",
            category="lore",
            memory_kind="lore",
            tags=["corrected"],
        )

        user = build_memory_snapshot(
            [plan, ticker],
            scope_type=USER_SNAPSHOT_SCOPE,
            max_chars=500,
            now=NOW,
        )
        guild = build_memory_snapshot(
            [corrected_lore],
            scope_type=GUILD_SNAPSHOT_SCOPE,
            max_chars=500,
            now=NOW,
        )

        self.assertEqual("", user.content_md)
        self.assertIn("MemberA says suxx2succ", guild.content_md)

    def test_labeled_jokes_and_emoji_meanings_stay_in_the_guild_warm_cache(self) -> None:
        memories = [
            _memory(
                1,
                "Broken deploys are moon launches",
                visibility="lore",
                category="lore",
                memory_kind="lore",
                tags=["inside_joke"],
            ),
            _memory(
                2,
                ":fatfroghmm: means confused or thinking",
                visibility="lore",
                category="lore",
                memory_kind="lore",
                tags=["emoji_meaning"],
            ),
        ]

        guild = build_memory_snapshot(
            memories,
            scope_type=GUILD_SNAPSHOT_SCOPE,
            max_chars=500,
            now=NOW,
        )

        self.assertIn("moon launches", guild.content_md)
        self.assertIn(":fatfroghmm:", guild.content_md)

    def test_snapshot_item_cap_bounds_always_on_context(self) -> None:
        built = build_memory_snapshot(
            [_memory(index, f"Preference {index}") for index in range(1, 20)],
            scope_type=USER_SNAPSHOT_SCOPE,
            max_chars=10_000,
            max_items=4,
            now=NOW,
        )

        self.assertEqual(4, len(built.content_md.splitlines()))
