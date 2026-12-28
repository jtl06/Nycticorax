from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, update

from db_fakes import DatabaseCase
from tool_fakes import offline_executor
from nycti.chat.action_confirmation import ActionConfirmationError
from nycti.chat.tool_io import RequestScope, ToolStatus
from nycti.db.models import ProcedureMemory, UserSettings
from nycti.memory.profile import MemoryPreferences
from nycti.procedures.service import ProcedureMemoryService
from nycti.procedures.skills import demote_skills, skill_names


WHO = dict(guild_id=11, channel_id=22, user_id=33)


class PersonalControlTests(DatabaseCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.scope = RequestScope(source_message_id=44, profile_before="Title: Navigator", **WHO)
        server = SimpleNamespace(id=11, me=object(), get_member=lambda uid: SimpleNamespace(id=uid))
        channel = SimpleNamespace(guild=server, permissions_for=lambda _: SimpleNamespace(
            view_channel=True, send_messages=True), send=AsyncMock())
        self.executor = offline_executor(database=self.database, memory_service=MemoryPreferences(),
                                         bot=SimpleNamespace(get_channel=lambda _: channel))
        async with self.sessions.begin() as db:
            db.add_all([UserSettings(user_id=uid, memory_enabled=True, personal_profile_md="Title: Navigator")
                        for uid in (33, 34)])

    async def call(self, tool, scope=None, **args):
        return await self.executor.execute(tool_name=tool, scope=scope or self.scope, arguments=json.dumps(args))

    async def test_atomic_undo_preserves_implicit_basket_and_cannot_replay(self):
        await self.call("profile_update", action="remove", old_text="Navigator")
        self.assertIsNotNone(self.scope.writes.undo)
        await self.call("watchlist", action="add", symbols=["XYZ"], finish=True)
        undo = self.scope.writes.undo
        for change in (dict(user_id=34), dict(guild_id=12), dict(channel_id=23)):
            self.assertIn("Only", await undo.restore(self.database, **(WHO | change)))
        self.assertIn("expired", await replace(undo, expires=0).restore(self.database, **WHO))
        self.assertIn("Undid", await undo.restore(self.database, **WHO))
        self.assertIn("Nothing", await undo.restore(self.database, **WHO))
        async with self.sessions() as db:
            row = await db.scalar(select(UserSettings).where(UserSettings.user_id == 33))
            self.assertIsNone(row.market_watchlist)
            self.assertEqual("Title: Navigator", row.personal_profile_md)

    async def test_same_value_after_intervening_edits_or_opt_out_is_not_the_same_version(self):
        await self.call("profile_update", action="replace", old_text="Navigator", new_text="Scout")
        undo = self.scope.writes.undo
        for name in ("Guide", "Scout"):
            async with self.sessions.begin() as db:
                await db.execute(update(UserSettings).where(UserSettings.user_id == 33)
                                 .values(personal_profile_md=f"Title: {name}"))
        self.assertIn("Nothing", await undo.restore(self.database, **WHO))
        await self.call("watchlist", action="replace", symbols=["AAA"], finish=True)
        async with self.sessions.begin() as db:
            await db.execute(update(UserSettings).where(UserSettings.user_id == 33).values(memory_enabled=False))
        self.assertIn("Nothing", await self.scope.writes.undo.restore(self.database, **WHO))

    async def test_failed_commit_does_not_mint_an_undo(self):
        with patch("sqlalchemy.ext.asyncio.AsyncSession.commit", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                await self.call("profile_update", action="remove", old_text="Navigator")
        self.assertIsNone(self.scope.writes.undo)
        self.assertTrue(self.scope.writes.uncertain)

    async def skill(self, action="save", steps=None, **context):
        return await self.call("skill", replace(self.scope, **context), action=action,
                               name="earnings brief", steps=steps)

    async def confirm(self, result, **overrides):
        return await self.executor.actions.confirm_action(result.proposal.proposal_id, **(WHO | overrides))

    async def test_confirmed_skill_is_not_a_shared_procedure_or_background_reinforcement_target(self):
        proposal = await self.skill(steps=["Summarize earnings guidance separately."])
        self.assertEqual(ToolStatus.ERROR, (await self.skill("load")).status)
        for change in (dict(channel_id=23), dict(user_id=34)):
            with self.assertRaises(ActionConfirmationError):
                await self.confirm(proposal, **change)
        self.assertIn("Saved", await self.confirm(proposal))
        for binding in (dict(user_id=34), dict(guild_id=12)):
            self.assertEqual(ToolStatus.ERROR, (await self.skill("load", **binding)).status)
        loaded = await self.skill("load")
        self.assertIn("guidance separately", loaded.content)
        row_id = int(loaded.metrics["personal_skill_ids"])
        svc = ProcedureMemoryService(settings=self.settings, llm_client=AsyncMock())
        async with self.sessions() as db:
            self.assertEqual([], await svc.retrieve(db, guild_id=11, query="earnings guidance"))
            self.assertEqual(0, await svc.demote(db, procedure_ids=[row_id]))
            row = await db.get(ProcedureMemory, row_id)
            self.assertEqual(("earnings brief",), await skill_names(db, 11, row.owner_settings_id))
        await demote_skills(self.database, 11, 34, [row_id])
        self.assertEqual(ToolStatus.OK, (await self.skill("load")).status)
        await demote_skills(self.database, 11, 33, [row_id])
        self.assertEqual(ToolStatus.ERROR, (await self.skill("load")).status)

    async def test_stale_skill_proposal_and_feedback_cannot_affect_replacement(self):
        await self.confirm(await self.skill(steps=["Compare earnings first."]))
        old_id = (await self.skill("load")).metrics["personal_skill_ids"]
        stale = await self.skill("forget")
        await self.confirm(await self.skill(steps=["Compare margins first."]))
        await demote_skills(self.database, 11, 33, old_id)
        self.assertIn("changed", await self.confirm(stale))
        self.assertIn("margins first", (await self.skill("load")).content)
        self.assertIn("Forgot", await self.confirm(await self.skill("forget")))
        self.assertEqual(ToolStatus.ERROR, (await self.skill("load")).status)

    async def test_sensitive_or_run_specific_steps_and_opt_out_are_rejected(self):
        for detail in ("@member", "https://example.org", "revenue $10B", "API key", "Dec 2026", 4):
            with self.subTest(detail=detail):
                self.assertIsNone((await self.skill(steps=[detail])).proposal)
        valid = await self.skill(steps=["Compare margins first."])
        async with self.sessions.begin() as db:
            await db.execute(update(UserSettings).where(UserSettings.user_id == 33).values(memory_enabled=False))
        self.assertIn("unchanged", await self.confirm(valid))
        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(ProcedureMemory)))
