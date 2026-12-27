from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from nycti.discord.memory import register_memory_commands
from nycti.memory.profile import ProfileEdit


class ProfileCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_chat_patches_cannot_delete_multiple_matches_or_truncate_an_existing_note(self):
        for prompt, original, patch in (
            ("remove tea from my profile", "I like tea\nEvening tea", ("remove", "tea", "")),
            ("add tea to my profile", "- tea", ("add", "", "tea")),
            ("add tea to my profile", "x" * 1599, ("add", "", "tea")),
            ("replace tea with mint in my profile", "tea", ("add", "", "mint")),
        ):
            with self.subTest(prompt=prompt), self.assertRaises(ValueError):
                ProfileEdit.requested(prompt, original).apply(*patch)

    def setUp(self):
        self.commands = {}
        def command(*, name, **_kwargs):
            def decorate(function):
                self.commands[name] = function
                return function
            return decorate
        self.session = SimpleNamespace(commit=AsyncMock())
        @asynccontextmanager
        async def session():
            yield self.session
        self.service = SimpleNamespace(apply_personal_profile_update=AsyncMock(return_value=True))
        self.bot = SimpleNamespace(
            tree=SimpleNamespace(command=command),
            database=SimpleNamespace(session=session),
            services=SimpleNamespace(memory=self.service),
            settings=SimpleNamespace(discord_admin_user_id=None),
        )
        self.interaction = SimpleNamespace(
            user=SimpleNamespace(id=1), response=SimpleNamespace(send_message=AsyncMock()),
        )
        register_memory_commands(self.bot)

    async def test_explicit_profile_edit_uses_existing_memory_service(self):
        await self.commands["memory"](self.interaction, profile_text="I prefer short replies.")
        self.service.apply_personal_profile_update.assert_awaited_once_with(
            self.session, user_id=1, profile_md="I prefer short replies.",
        )
        self.session.commit.assert_awaited_once()

    async def test_admin_cannot_enable_or_share_another_members_memory(self):
        self.bot.settings.discord_admin_user_id = self.interaction.user.id
        for name, action in (
            ("enable", {"enable": True}),
            ("share", {"memory_id": 1, "visibility": "guild_shared"}),
        ):
            with self.subTest(name):
                await self.commands["memory"](self.interaction, userid="2", **action)
                self.assertTrue(self.interaction.response.send_message.await_args.kwargs["ephemeral"])
        self.session.commit.assert_not_awaited()

    async def test_false_counts_as_an_action_and_only_explicit_disable_writes(self):
        self.service.set_enabled = AsyncMock()
        self.service.clear_personal_profile = AsyncMock()
        send = self.interaction.response.send_message
        await self.commands["memory"](self.interaction, enable=False, clear_profile=False)
        send.assert_awaited_with("Use only one memory action at a time.", ephemeral=True)
        await self.commands["memory"](self.interaction, clear_profile=False)
        send.assert_awaited_with(
            "Use `true` for profile view/clear actions; `false` does not change memory settings.", ephemeral=True,
        )
        self.service.clear_personal_profile.assert_not_awaited()
        self.session.commit.assert_not_awaited()
        await self.commands["memory"](self.interaction, enable=False)
        self.service.set_enabled.assert_awaited_once_with(self.session, 1, False)
        self.session.commit.assert_awaited_once()

    async def test_visibility_requires_both_fields_and_passes_the_actual_owner_and_guild(self):
        self.interaction.guild_id = 3
        self.service.set_memory_visibility = AsyncMock(return_value=SimpleNamespace(id=7, visibility="lore"))
        memory = self.commands["memory"]
        for partial in ({"memory_id": 7}, {"visibility": "lore"}):
            await memory(self.interaction, **partial)
            self.interaction.response.send_message.assert_awaited_with(
                "Changing visibility requires both `memory_id` and `visibility`.", ephemeral=True,
            )
        self.session.commit.assert_not_awaited()
        await memory(self.interaction, memory_id=7, visibility="lore")
        self.service.set_memory_visibility.assert_awaited_once_with(
            self.session, requester_user_id=1, guild_id=3, memory_id=7, visibility="lore",
        )
        self.session.commit.assert_awaited_once()
        self.interaction.response.send_message.assert_awaited_with("Memory `7` visibility is now `lore`.", ephemeral=True)

    async def test_non_owner_cannot_edit_someone_elses_profile(self):
        await self.commands["memory"](self.interaction, userid="2", profile_text="Changed note")
        self.service.apply_personal_profile_update.assert_not_awaited()

    async def test_profile_edit_rejects_oversized_and_conflicting_actions(self):
        await self.commands["memory"](self.interaction, profile_text="x" * 1601)
        await self.commands["memory"](self.interaction, enable=True, profile_text="Changed note")
        self.service.apply_personal_profile_update.assert_not_awaited()
