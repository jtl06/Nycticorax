import unittest
from types import SimpleNamespace

from db_fakes import DatabaseCase
from nycti.member_aliases import (
    MemberAliasService,
    format_member_alias_list,
    format_member_reference_block,
    member_alias_matches,
    normalize_member_alias,
    normalize_member_note,
)

GUILD_ID = 456


def _observed_member() -> SimpleNamespace:
    return SimpleNamespace(
        id=123,
        bot=False,
        name="MemberA_user",
        global_name="MemberA.global",
        display_name="MemberA",
    )


class MemberAliasTests(unittest.TestCase):
    def test_normalize_member_alias(self) -> None:
        for name, raw, expected in (
            ("trims_whitespace", "  MemberB  ", "MemberB"),
            ("accepts_multiword", "great top scorer", "great top scorer"),
            ("rejects_empty", "", None),
            ("rejects_slash", "bad/alias", None),
            ("rejects_over_40_chars", "x" * 41, None),
        ):
            with self.subTest(name):
                self.assertEqual(expected, normalize_member_alias(raw))

    def test_normalize_member_note_collapses_and_caps(self) -> None:
        note = normalize_member_note("  plays   ranked\nusually  ")
        self.assertEqual(note, "plays ranked usually")
        self.assertLessEqual(len(normalize_member_note("x" * 300)), 160)

    def test_format_member_alias_list(self) -> None:
        rendered = format_member_alias_list(
            [SimpleNamespace(id=7, alias="MemberB", user_id=123, note="plays ranked")]
        )
        self.assertIn("`7` `MemberB` -> <@123> - plays ranked", rendered)

    def test_member_alias_matches_whole_token_case_insensitive(self) -> None:
        self.assertTrue(member_alias_matches("MemberB", "so what about MemberB?"))
        self.assertFalse(member_alias_matches("MemberB", "MemberB81 was talking"))
        self.assertFalse(member_alias_matches("MemberB", "targets move fast"))

    def test_format_member_reference_block_includes_exact_ping_token(self) -> None:
        identity = SimpleNamespace(
            user_id=123, display_name="MemberA", global_name="MemberA.global", username="MemberA_user",
        )
        self.assertEqual(
            "- MemberA: <@123> (user_id=123; also MemberA.global, MemberA_user)",
            format_member_reference_block([], [identity]),
        )


class MemberIdentityPersistenceTests(DatabaseCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.service = MemberAliasService()

    async def _remember(self, member: SimpleNamespace, *, commit: bool = True) -> int:
        async with self.sessions() as session:
            changed = await self.service.remember_observed_members(session, guild_id=GUILD_ID, members=[member])
            if commit:
                await session.commit()
        return changed

    async def _references(self, text: str):  # type: ignore[no-untyped-def]
        async with self.sessions() as session:
            return await self.service.list_matching_references(session, guild_id=GUILD_ID, text=text)

    async def test_observed_identity_is_retained_and_matches_names(self) -> None:
        member = _observed_member()

        self.assertEqual(1, await self._remember(member))
        self.assertFalse(self.service.needs_identity_update(guild_id=GUILD_ID, member=member))
        _, identities = await self._references("Tell MemberA the build is ready.")

        self.assertEqual(
            [(123, "MemberA_user", "MemberA.global", "MemberA")],
            [(item.user_id, item.username, item.global_name, item.display_name) for item in identities],
        )
        self.service.forget_observed_members(guild_id=GUILD_ID, members=[member])
        self.assertTrue(self.service.needs_identity_update(guild_id=GUILD_ID, member=member))

    async def test_observed_identity_updates_only_after_name_change(self) -> None:
        member = _observed_member()
        self.assertEqual(1, await self._remember(member))
        self.assertEqual(0, await self._remember(member, commit=False))

        member.display_name = "MemberA Prime"
        self.assertTrue(self.service.needs_identity_update(guild_id=GUILD_ID, member=member))
        self.assertEqual(1, await self._remember(member))

        _, identities = await self._references("ping MemberA Prime")
        self.assertEqual(["MemberA Prime"], [item.display_name for item in identities])

    async def test_matching_references_batches_aliases_and_identities(self) -> None:
        async with self.sessions() as session:
            await self.service.set_alias(
                session, guild_id=GUILD_ID, user_id=789, alias="MemberB", note="tracks semis", created_by_id=123,
            )
            await self.service.remember_observed_members(session, guild_id=GUILD_ID, members=[_observed_member()])
            aliases, identities = await self.service.list_matching_references(
                session, guild_id=GUILD_ID, text="Tell MemberA and MemberB the market is open.",
            )

        self.assertEqual([(789, "MemberB", "tracks semis")], [(i.user_id, i.alias, i.note) for i in aliases])
        self.assertEqual([(123, "MemberA")], [(item.user_id, item.display_name) for item in identities])

    async def test_alias_upsert_and_delete_are_case_insensitive_and_guild_scoped(self) -> None:
        async with self.sessions() as session:
            first = await self.service.set_alias(
                session, guild_id=GUILD_ID, user_id=1, alias="MemberB", note="", created_by_id=None,
            )
            second = await self.service.set_alias(
                session, guild_id=GUILD_ID, user_id=2, alias=" memberb ", note="new", created_by_id=None,
            )
            self.assertEqual(first.id, second.id)
            self.assertEqual((2, "memberb", "new"), (second.user_id, second.alias, second.note))
            self.assertFalse(await self.service.delete_alias(session, guild_id=999, alias="MEMBERB"))
            self.assertFalse(await self.service.delete_alias(session, guild_id=GUILD_ID, alias="bad/alias"))
            self.assertTrue(await self.service.delete_alias(session, guild_id=GUILD_ID, alias="MEMBERB"))
            self.assertEqual([], await self.service.list_aliases(session, guild_id=GUILD_ID))


if __name__ == "__main__":
    unittest.main()
