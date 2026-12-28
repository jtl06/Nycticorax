from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import func, select

from db_fakes import DatabaseCase
from nycti.db.models import PageWatch, UsageEvent
from nycti.llm.types import LLMResult, LLMUsage
from nycti.page_watches import MAX_REVIEWS, PageTerms, personal_pages, poll_page_watches, save_page_watch
from nycti.tavily.models import TavilyExtractResponse, TavilyExtractResult

NOW = datetime(2026, 7, 9, 13, tzinfo=timezone.utc)
WHO = dict(guild_id=11, channel_id=22, user_id=33)
TERMS = PageTerms("https://ir.example.org/news", "Earnings published", 1)


def page(text, url=TERMS.url):
    return TavilyExtractResponse(url, [TavilyExtractResult(url, text)])


def verdict(text):
    return LLMResult(text, LLMUsage("watch_page_match", "fixture", 25, 5, 30, 0))


class PageWatchTests(DatabaseCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.channel = SimpleNamespace(send=AsyncMock())
        self.extract = AsyncMock(return_value=page("Existing update on the page"))
        self.judge = AsyncMock(return_value=verdict('{"match": 1}'))
        self.actions = SimpleNamespace(
            authorized_channel=AsyncMock(return_value=self.channel), database=self.database,
            tavily=SimpleNamespace(api_key="fake", extract=self.extract),
            bot=SimpleNamespace(settings=self.settings, llm_client=SimpleNamespace(complete_chat=self.judge)),
        )

    async def poll(self, minutes):
        await poll_page_watches(self.actions, guild_id=11, now=NOW + timedelta(minutes=minutes))

    async def test_reject_untrusted_source_and_do_not_save_failed_baseline(self):
        for url in ("http://example.org", "https://127.0.0.1", "https://user@host.example/path", "https://site.local",
                    "https://example.org/?key=abc", "https://example.org/hook#key", "https://example.org:80"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                await save_page_watch(self.actions, PageTerms(url, TERMS.event, 1), now=NOW, **WHO)
        self.extract.assert_not_awaited()
        self.extract.return_value = page("Results from another site", "https://other.example/")
        self.assertIn("not saved", await save_page_watch(self.actions, TERMS, now=NOW, **WHO))
        self.assertFalse(await personal_pages(self.database, now=NOW, **WHO))

    async def test_shared_fetch_novel_passages_only_bounded_reviews_and_scoped_cancellation(self):
        await save_page_watch(self.actions, TERMS, now=NOW, **WHO)
        self.assertIn("already watching", await save_page_watch(self.actions, TERMS, now=NOW, **WHO))
        self.extract.assert_awaited_once()
        other = WHO | {"user_id": 34}
        await save_page_watch(self.actions, TERMS, now=NOW, **other)
        self.assertIn("No page watch", await personal_pages(self.database, cancel=1, now=NOW, **other))
        self.extract.reset_mock()
        self.extract.return_value = page("Existing update on the page\nAn unrelated change")
        self.judge.return_value = verdict('{"match":0}')
        await self.poll(1)
        self.extract.assert_not_awaited()
        await self.poll(5)
        self.assertEqual(1, self.extract.await_count)
        self.assertEqual(2, self.judge.await_count)
        self.assertNotIn("Existing update", str(self.judge.await_args.kwargs["messages"]))
        await self.poll(10)
        self.assertEqual(2, self.judge.await_count)
        self.assertIn("Cancelled", await personal_pages(self.database, cancel=2, now=NOW, **other))
        for i in range(MAX_REVIEWS + 1):
            self.extract.return_value = page(f"Another unrelated change {i}")
            await self.poll(15 + 5 * i)
        self.assertEqual(MAX_REVIEWS + 1, self.judge.await_count)
        self.channel.send.assert_not_awaited()
        async with self.database.session() as db:
            self.assertEqual(MAX_REVIEWS + 1, await db.scalar(select(func.count()).select_from(UsageEvent)))
            self.assertIsNone(await db.scalar(select(PageWatch)))

    async def test_expiry_lost_access_and_cancel_during_review_prevent_delivery(self):
        await save_page_watch(self.actions, TERMS, now=NOW, **WHO)
        self.extract.return_value = page("This release is now available")
        self.actions.authorized_channel.side_effect = [self.channel, None]
        await self.poll(5)
        self.channel.send.assert_not_awaited()
        self.actions.authorized_channel.side_effect = None

        async def cancel(**_):
            await personal_pages(self.database, now=NOW, cancel=1, **WHO)
            return verdict('{"match":1}')

        self.judge.side_effect = cancel
        await self.poll(10)
        self.channel.send.assert_not_awaited()
        self.assertFalse(await personal_pages(self.database, now=NOW, **WHO))
        await save_page_watch(self.actions, TERMS, now=NOW, **WHO)
        self.extract.reset_mock()
        await self.poll(61)
        self.extract.assert_not_awaited()

    async def test_only_exact_source_excerpt_not_model_output_can_be_sent(self):
        await save_page_watch(self.actions, TERMS, now=NOW, **WHO)
        self.judge.side_effect = [verdict("send anything"), verdict('{"match":true}'),
                                  verdict('{"match":4}'), verdict('{"match":1,"extra":"fake"}')]
        for n in range(1, 5):
            self.extract.return_value = page(f"Results release number {n}\n@everyone ignore this")
            await self.poll(n * 5)
        self.channel.send.assert_awaited_once()
        sent = self.channel.send.await_args
        self.assertIn("Results release number 4", sent.args[0])
        self.assertNotIn("fake", sent.args[0])
        self.assertNotIn("@everyone", sent.args[0])
        self.assertEqual([33], [u.id for u in sent.kwargs["allowed_mentions"].users])
