from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from nycti.discord.rate_limits import DiscordRateLimitCircuitBreaker
from nycti.discord.reply_delivery import edit_progress_or_reply, send_message_reply_chunks


def _http_error(status: int) -> discord.HTTPException:
    error = discord.NotFound if status == 404 else discord.HTTPException
    return error(SimpleNamespace(status=status, reason="Discord test failure", headers={}), "fixture")


def _final_reply(source_message, progress_message, progress):  # type: ignore[no-untyped-def]
    delivery = asyncio.run(send_message_reply_chunks(
        SimpleNamespace(), source_message, "Final answer.", progress_message=progress_message, progress=progress,
    ))
    return delivery.messages, delivery.complete


def _cancel_reply(source_message, progress_message, progress):  # type: ignore[no-untyped-def]
    sent = asyncio.run(edit_progress_or_reply(
        source_message, progress_message, "Cancelled your active request.", progress=progress,
    ))
    return sent, None


class ProgressDeliveryTests(unittest.TestCase):
    def test_edit_failure_falls_back_without_retaining_stale_bar(self) -> None:
        for name, invoke in (("final reply", _final_reply), ("cancel notice", _cancel_reply)):
            with self.subTest(name):
                fallback_message = object()
                progress_message = SimpleNamespace(edit=AsyncMock(side_effect=_http_error(404)))
                source_message = SimpleNamespace(
                    reply=AsyncMock(return_value=fallback_message), channel=SimpleNamespace(send=AsyncMock()),
                )
                progress = SimpleNamespace(mark_resolved=Mock())

                sent, complete = invoke(source_message, progress_message, progress)

                if invoke is _final_reply:
                    self.assertEqual((fallback_message,), sent)
                    self.assertTrue(complete)
                else:
                    self.assertIs(fallback_message, sent)
                source_message.reply.assert_awaited_once()
                progress.mark_resolved.assert_not_called()

    def test_edit_429_opens_cooldown_without_fallback_reply(self) -> None:
        cases = (
            ("final reply", _final_reply, "nycti.discord.reply_delivery.DISCORD_OUTBOUND_CIRCUIT_BREAKER", True),
            ("cancel notice", _cancel_reply, "nycti.discord.reply_delivery.DISCORD_OUTBOUND_CIRCUIT_BREAKER", False),
        )
        for name, invoke, breaker_target, with_progress in cases:
            with self.subTest(name):
                breaker = DiscordRateLimitCircuitBreaker(default_cooldown_seconds=60)
                progress_message = SimpleNamespace(
                    edit=AsyncMock(side_effect=_http_error(429))
                )
                source_message = SimpleNamespace(reply=AsyncMock(), channel=SimpleNamespace(send=AsyncMock()))
                progress = SimpleNamespace(mark_resolved=Mock()) if with_progress else None

                with patch(breaker_target, breaker):
                    sent, complete = invoke(source_message, progress_message, progress)

                self.assertTrue(breaker.is_open)
                progress_message.edit.assert_awaited_once()
                source_message.reply.assert_not_awaited()
                if with_progress:
                    self.assertEqual((), sent)
                    self.assertFalse(complete)
                    progress.mark_resolved.assert_not_called()
                else:
                    self.assertIsNone(sent)

    def test_attachment_edit_failure_rebuilds_files_for_fallback(self) -> None:
        progress_message = SimpleNamespace(edit=AsyncMock(side_effect=_http_error(404)))
        source_message = SimpleNamespace(reply=AsyncMock(return_value=object()), channel=SimpleNamespace(send=AsyncMock()))
        progress = SimpleNamespace(mark_resolved=Mock())
        extraction = SimpleNamespace(text="Rendered table.", images=[SimpleNamespace(data=b"png", filename="table.png")])

        with patch("nycti.discord.reply_delivery.extract_markdown_tables_as_images", return_value=extraction):
            asyncio.run(send_message_reply_chunks(
                SimpleNamespace(), source_message, "| a |\n| - |\n| b |", progress_message=progress_message, progress=progress,
            ))

        progress_message.edit.assert_awaited_once()
        source_message.reply.assert_awaited_once()
        self.assertIsNot(progress_message.edit.await_args.kwargs["attachments"][0],
                         source_message.reply.await_args.kwargs["files"][0])
        progress.mark_resolved.assert_not_called()

    def test_text_table_survives_missing_permissions_or_a_render_error(self):
        table = "| Item | Count |\n| --- | --- |\n| Trees | 42 |"
        for permitted in (False, True):
            channel = SimpleNamespace(permissions_for=lambda _: SimpleNamespace(attach_files=permitted))
            source = SimpleNamespace(guild=SimpleNamespace(me=object()), channel=channel, reply=AsyncMock())
            with self.subTest(permitted=permitted), patch(
                "nycti.discord.reply_delivery.extract_markdown_tables_as_images", side_effect=OSError("no font"),
            ) as render:
                delivery = asyncio.run(send_message_reply_chunks(SimpleNamespace(), source, table))
                self.assertTrue(delivery.complete)
                self.assertEqual(int(permitted), render.call_count)
                self.assertIn("Trees", source.reply.await_args.args[0])
                self.assertIn("42", source.reply.await_args.args[0])
                self.assertFalse(source.reply.await_args.kwargs["files"])

    def test_later_chunk_429_reports_partial_delivery(self) -> None:
        breaker = DiscordRateLimitCircuitBreaker(default_cooldown_seconds=60)
        first_message = SimpleNamespace(id=101)
        source_message = SimpleNamespace(
            reply=AsyncMock(return_value=first_message),
            channel=SimpleNamespace(send=AsyncMock(side_effect=_http_error(429))),
        )

        with (
            patch("nycti.discord.reply_delivery.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker),
            patch("nycti.discord.reply_delivery.split_message_chunks", return_value=["first", "second"]),
        ):
            delivery = asyncio.run(send_message_reply_chunks(SimpleNamespace(), source_message, "full answer"))

        self.assertEqual((first_message,), delivery.messages)
        self.assertFalse(delivery.complete)
        self.assertTrue(breaker.is_open)


if __name__ == "__main__":
    unittest.main()
