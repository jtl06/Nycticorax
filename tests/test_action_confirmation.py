import asyncio
from datetime import datetime, timedelta, timezone
import unittest

from nycti.chat.action_confirmation import (
    ActionConfirmationError,
    ActionConfirmationStore,
    ActionKind,
    ChannelMessageAction,
    ReminderAction,
    append_authoritative_action_cards,
    render_action_proposal_card,
)

# The requester context bound at proposal time; propose() calls the channel request_channel_id.
CONTEXT = {"guild_id": 1, "channel_id": 10, "user_id": 20}


def _send(text: str = "Deploy is live.") -> ChannelMessageAction:
    return ChannelMessageAction(target_channel_id=999, message_text=text)


class ActionConfirmationStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 7, 10, 18, 0, tzinfo=timezone.utc)
        self.store = ActionConfirmationStore(
            proposal_ttl=timedelta(minutes=5),
            capability_ttl=timedelta(seconds=30),
            now=lambda: self.now,
        )

    async def _propose(self, store=None, *, kind=ActionKind.SEND_CHANNEL_MESSAGE, payload=None, **binding):  # type: ignore[no-untyped-def]
        values = {"guild_id": 1, "request_channel_id": 10, "user_id": 20, "source_message_id": 30} | binding
        return await (store or self.store).propose(kind=kind, payload=payload or _send(), **values)

    async def _confirm(self, proposal, store=None, **overrides):  # type: ignore[no-untyped-def]
        return await (store or self.store).confirm(proposal.proposal_id, **(CONTEXT | overrides))

    async def _consume(self, capability, **overrides):  # type: ignore[no-untyped-def]
        return await self.store.consume(capability.token, **(CONTEXT | overrides))

    async def test_confirmation_mints_bound_single_use_capability(self) -> None:
        proposal = await self._propose()
        capability = await self._confirm(proposal)

        self.assertEqual(proposal, await self._consume(capability))
        with self.assertRaisesRegex(ActionConfirmationError, "invalid, expired, or already used"):
            await self._consume(capability)

    async def test_wrong_user_or_channel_cannot_confirm(self) -> None:
        proposal = await self._propose()
        for overrides, message in (
            ({"user_id": 21}, "Only the user"),
            ({"channel_id": 11}, "same server and channel"),
            ({"guild_id": 2}, "same server and channel"),
        ):
            with self.subTest(**overrides), self.assertRaisesRegex(ActionConfirmationError, message):
                await self._confirm(proposal, **overrides)

    async def test_wrong_identity_does_not_burn_capability(self) -> None:
        proposal = await self._propose()
        capability = await self._confirm(proposal)

        with self.assertRaisesRegex(ActionConfirmationError, "Only the user"):
            await self._consume(capability, user_id=21)
        self.assertEqual(proposal, await self._consume(capability))

    async def test_concurrent_confirmation_mints_only_one_capability(self) -> None:
        proposal = await self._propose()

        results = await asyncio.gather(*(self._confirm(proposal) for _ in range(2)), return_exceptions=True)

        capabilities = [result for result in results if not isinstance(result, Exception)]
        failures = [result for result in results if isinstance(result, ActionConfirmationError)]
        self.assertEqual(1, len(capabilities))
        self.assertEqual(1, len(failures))

    async def test_pending_limit_is_per_principal_and_never_evicts_another_user(self) -> None:
        store = ActionConfirmationStore(max_pending=1, now=lambda: self.now)
        first = await self._propose(store, payload=_send("First"))

        with self.assertRaisesRegex(ActionConfirmationError, "maximum number"):
            await self._propose(store, payload=_send("Second"), source_message_id=31)
        other_user = await self._propose(store, payload=_send("Other"), user_id=21, source_message_id=32)

        self.assertNotEqual(first.proposal_id, other_user.proposal_id)
        capability = await self._confirm(first, store)
        self.assertEqual(first, capability.proposal)

    async def test_store_rejects_mismatched_payload_and_invalid_identity_binding(self) -> None:
        with self.assertRaisesRegex(ActionConfirmationError, "exact reminder payload"):
            await self._propose(kind=ActionKind.CREATE_REMINDER, payload=_send("Not a reminder"))
        with self.assertRaisesRegex(ActionConfirmationError, "positive Discord IDs"):
            await self._propose(payload=_send("Deploy"), guild_id=0)

    async def test_proposals_and_capabilities_expire(self) -> None:
        proposal = await self._propose()
        self.now += timedelta(minutes=6)
        with self.assertRaisesRegex(ActionConfirmationError, "missing, expired"):
            await self._confirm(proposal)

        capability = await self._confirm(await self._propose())
        self.now += timedelta(seconds=31)
        with self.assertRaisesRegex(ActionConfirmationError, "invalid, expired"):
            await self._consume(capability)

    async def test_server_rendered_cards_bind_exact_payload_and_neutralize_mentions(self) -> None:
        send_proposal = await self._propose(payload=_send("Deploy\n@everyone now"))
        reminder_proposal = await self._propose(
            kind=ActionKind.CREATE_REMINDER,
            payload=ReminderAction(
                reminder_text="Review launch",
                remind_at_utc=self.now + timedelta(hours=1),
                timezone_name="UTC",
                local_remind_at_text="2026-07-10 19:00:00 UTC",
                assumed_time=False,
            ),
            source_message_id=31,
        )

        send_card = render_action_proposal_card(send_proposal)
        reminder_card = render_action_proposal_card(reminder_proposal)

        self.assertIn(send_proposal.proposal_id, send_card)
        self.assertIn("`999`", send_card)
        self.assertIn('"Deploy\\n@\\u200beveryone now"', send_card)
        self.assertNotIn("@everyone", send_card)
        self.assertIn(reminder_proposal.proposal_id, reminder_card)
        self.assertIn("2026-07-10 19:00:00 UTC", reminder_card)
        self.assertIn('"Review launch"', reminder_card)

    async def test_server_rendered_card_escapes_bidi_and_invisible_controls(self) -> None:
        card = render_action_proposal_card(await self._propose(payload=_send("approve $100\u202eUSD\u2066\u200b")))

        for control in ("\u202e", "\u2066", "\u200b"):
            escaped = control.encode("unicode_escape").decode()
            with self.subTest(control=escaped):
                self.assertIn(escaped, card)
                self.assertNotIn(control, card)

    async def test_authoritative_card_is_appended_when_model_omits_it(self) -> None:
        proposal = await self._propose()
        card = render_action_proposal_card(proposal)
        delivered = append_authoritative_action_cards(
            "The model incorrectly said the action was already done.",
            [proposal],
        )

        self.assertIn("Server-validated pending action", delivered)
        self.assertIn(card, delivered)
        self.assertIn(proposal.proposal_id, delivered)
        self.assertNotIn("The model incorrectly said", delivered)
        self.assertNotIn("Additional model commentary", delivered)


if __name__ == "__main__":
    unittest.main()
