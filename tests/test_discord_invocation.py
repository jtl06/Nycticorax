import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nycti.discord.invocation import (
    DiscordInvocationPolicy,
    InvocationReason,
    has_explicit_name_prefix,
    strip_explicit_name_prefix,
)


class InvocationHelpersTests(unittest.TestCase):
    def test_explicit_name_requires_leading_address_and_cleanup_only_removes_it(self) -> None:
        for text, expected in (("Hey Nycti, can you help?", True), ("nycti: can you help?", True),
                               ("What does Nycti mean?", False), ("Nycticorax is a genus", False)):
            with self.subTest(text=text):
                self.assertEqual(expected, has_explicit_name_prefix(text, invocation_name="Nycti"))
        with self.subTest("cleanup"):
            self.assertEqual(
                strip_explicit_name_prefix("Hey Nycti, what does Nycti mean?", invocation_name="Nycti"),
                "what does Nycti mean?",
            )


class BotInvocationPolicyTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _bot(*, modes: tuple[str, ...], guild_id: int = 1) -> SimpleNamespace:
        return SimpleNamespace(
            user=SimpleNamespace(id=99),
            invocation_policy=DiscordInvocationPolicy(
                modes=frozenset(modes),
                invocation_name="Nycti",
                configured_guild_id=guild_id,
            ),
        )

    @staticmethod
    def _message(
        content: str,
        *,
        channel_id: int = 10,
        user_id: int = 20,
        guild_id: int | None = 1,
        author_is_bot: bool = False,
        reference: object | None = None,
        mentions: list[object] | None = None,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            content=content,
            author=SimpleNamespace(id=user_id, bot=author_is_bot),
            guild=None if guild_id is None else SimpleNamespace(id=guild_id),
            channel=SimpleNamespace(id=channel_id, fetch_message=AsyncMock()),
            reference=reference,
            mentions=mentions or [],
        )

    async def _reason(
        self,
        bot: SimpleNamespace,
        message: SimpleNamespace,
    ) -> InvocationReason | None:
        return await bot.invocation_policy.reason_for(message, bot_user=bot.user)

    async def test_mention_reply_is_the_compatible_direct_mode(self) -> None:
        bot = self._bot(modes=("mention_reply",))
        message = self._message("<@99> hello", mentions=[SimpleNamespace(id=99)])

        self.assertIs(await self._reason(bot, message), InvocationReason.MENTION)

        # A direct reply remains identifiable as a reply even when Discord also
        # includes a mention of the replied-to bot.
        original = SimpleNamespace(author=SimpleNamespace(id=99))
        message.reference = SimpleNamespace(message_id=7, resolved=None)
        message.channel.fetch_message.return_value = original
        self.assertIs(await self._reason(bot, message), InvocationReason.REPLY)

    async def test_failed_reply_lookup_is_not_a_reply_but_mention_still_counts(self) -> None:
        bot = self._bot(modes=("mention_reply",))
        message = self._message(
            "hello", reference=SimpleNamespace(message_id=7, resolved=None)
        )
        message.channel.fetch_message.side_effect = RuntimeError("missing")

        self.assertIsNone(await self._reason(bot, message))
        message.mentions = [SimpleNamespace(id=99)]
        self.assertIs(await self._reason(bot, message), InvocationReason.MENTION)

    async def test_explicit_name_mode_does_not_match_discussion_of_the_name(self) -> None:
        bot = self._bot(modes=("explicit_name",))

        self.assertIs(
            await self._reason(bot, self._message("Nycti, can you help?")),
            InvocationReason.EXPLICIT_NAME,
        )
        self.assertIsNone(
            await self._reason(bot, self._message("What does Nycti mean?"))
        )
        replying_to_person = self._message(
            "Nycti, can you help?",
            reference=SimpleNamespace(
                message_id=7, resolved=SimpleNamespace(author=SimpleNamespace(id=55))
            ),
        )
        self.assertIs(
            await self._reason(bot, replying_to_person),
            InvocationReason.EXPLICIT_NAME,
        )

    async def test_untriggerable_messages_fail_closed(self) -> None:
        all_modes = ("mention_reply", "explicit_name")
        cases = (
            ("reply to a person", ("mention_reply",),
             dict(content="What do you mean?", reference=SimpleNamespace(message_id=7, resolved=None)), 55),
            ("name without explicit_name mode", ("mention_reply",), dict(content="Nycti, help"), None),
            ("mention without mention_reply mode", ("explicit_name",),
             dict(content="<@99> help", mentions=[SimpleNamespace(id=99)]), None),
            ("bot author", all_modes, dict(content="Nycti, help", author_is_bot=True), None),
            ("dm", all_modes, dict(content="Nycti, help", guild_id=None), None),
            ("wrong guild", all_modes, dict(content="Nycti, help", guild_id=2), None),
        )
        for name, modes, message_kwargs, replied_author_id in cases:
            with self.subTest(name):
                bot = self._bot(modes=modes)
                message = self._message(**message_kwargs)
                if replied_author_id is not None:
                    message.channel.fetch_message.return_value = SimpleNamespace(
                        author=SimpleNamespace(id=replied_author_id)
                    )
                self.assertIsNone(await self._reason(bot, message))
