from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from nycti.chat.action_confirmation import ActionConfirmationError
from nycti.discord.actions import (
    confirm_action_proposal,
    format_confirmation_failure,
    normalize_proposal_id,
    register_action_commands,
)
from nycti.discord.common import SERVER_ONLY_MESSAGE
from nycti.discord.rate_limits import DiscordRateLimitCircuitBreaker


class _Executor:
    def __init__(self) -> None:
        self.calls: list[dict[str, int | str]] = []

    async def confirm_action(self, proposal_id: str, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append({"proposal_id": proposal_id, **kwargs})
        return "Confirmed."


class _RateLimit(Exception):
    status = 429


def _confirm_command():
    commands = {}
    register_action_commands(SimpleNamespace(tree=SimpleNamespace(
        command=lambda *, name, **_kwargs: lambda callback: commands.setdefault(name, callback),
    )))
    return commands["confirm"]


def _interaction(**overrides):
    fields = dict(
        guild_id=1, channel_id=2, user=SimpleNamespace(id=3), followup=SimpleNamespace(send=AsyncMock()),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


class ActionCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_normalize_proposal_id_accepts_display_form(self) -> None:
        self.assertEqual("act_123", normalize_proposal_id("`proposal:act_123`"))

    async def test_confirmation_uses_exact_interaction_identity(self) -> None:
        executor = _Executor()
        bot = SimpleNamespace(services=SimpleNamespace(actions=executor))

        result = await confirm_action_proposal(bot, proposal_id="proposal:act_123", guild_id=1, channel_id=2, user_id=3)

        self.assertEqual("Confirmed.", result)
        self.assertEqual([{"proposal_id": "act_123", "guild_id": 1, "channel_id": 2, "user_id": 3}], executor.calls)

    def test_timeout_and_unknown_failures_never_claim_nothing_executed(self) -> None:
        timeout_message = format_confirmation_failure(TimeoutError())
        unknown_message = format_confirmation_failure(RuntimeError("lost acknowledgement"))

        self.assertIn("status is unknown", timeout_message)
        self.assertIn("check", timeout_message.casefold())
        self.assertNotIn("before the action could execute", timeout_message)
        self.assertIn("may have completed", unknown_message)
        self.assertIn("check", unknown_message.casefold())
        self.assertNotIn("failed safely", unknown_message)

    def test_known_confirmation_error_remains_precise(self) -> None:
        error = ActionConfirmationError("wrong_user", "Only the requester can confirm this.")

        self.assertEqual("Only the requester can confirm this.", format_confirmation_failure(error))

    async def test_confirm_outside_a_server_is_rejected_before_deferring(self) -> None:
        interaction = _interaction(guild_id=None)

        await _confirm_command()(interaction, "act_123")

        interaction.response.defer.assert_not_awaited()
        self.assertEqual(SERVER_ONLY_MESSAGE, interaction.response.send_message.await_args.args[0])
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    async def test_confirm_does_not_send_followup_after_action_429(self) -> None:
        breaker = DiscordRateLimitCircuitBreaker(default_cooldown_seconds=60)
        interaction = _interaction()

        async def trip_rate_limit(*_args, **_kwargs) -> str:
            breaker.record_exception(_RateLimit())
            return "Channel send paused."

        with (
            patch("nycti.discord.actions.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker),
            patch("nycti.discord.actions.confirm_action_proposal", side_effect=trip_rate_limit),
        ):
            await _confirm_command()(interaction, "act_123")

        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
