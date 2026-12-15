import unittest

from nycti.youtube import (
    YouTubeTranscriptClient,
    YouTubeTranscriptDisabledError,
    extract_youtube_video_id,
    format_youtube_transcript_for_summary,
    format_youtube_transcript_message,
    format_youtube_transcript_summary_message,
)
from nycti.youtube.models import YouTubeTranscriptResponse, YouTubeTranscriptSegment

_VIDEO_ID = "dQw4w9WgXcQ"
_TRACK_LIST = (
    '<transcript_list>'
    '<track id="0" name="" lang_code="es" lang_original="Spanish" lang_translated="Spanish"/>'
    '<track id="1" name="" lang_code="en" lang_original="English" lang_translated="English"/>'
    "</transcript_list>"
)
_WATCH_PAGE = (
    '<html><script>ytInitialPlayerResponse = {"captions":'
    '{"playerCaptionsTracklistRenderer":{"captionTracks":['
    '{"baseUrl":"https://example.com/caption?lang=en","languageCode":"en",'
    '"name":{"simpleText":"English"}}'
    "]}}};</script></html>"
)


def _response(segments: list[YouTubeTranscriptSegment], *, is_generated: bool = False) -> YouTubeTranscriptResponse:
    return YouTubeTranscriptResponse(
        video_id=_VIDEO_ID,
        requested_url=f"https://youtu.be/{_VIDEO_ID}",
        transcript_url=f"https://video.google.com/timedtext?v={_VIDEO_ID}",
        language_code="en",
        language_name="English",
        is_generated=is_generated,
        segments=segments,
    )


def _segment(start: float, text: str) -> YouTubeTranscriptSegment:
    return YouTubeTranscriptSegment(start_seconds=start, duration_seconds=2, text=text)


class YouTubeTranscriptClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_transcript_track_sources(self) -> None:
        cases = (
            {
                "name": "preferred track from track list",
                "url": f"https://www.youtube.com/watch?v={_VIDEO_ID}",
                "track_list": _TRACK_LIST,
                "watch_page": None,
                "events": (
                    '{"events":['
                    '{"tStartMs":0,"dDurationMs":2000,"segs":[{"utf8":"hello "},{"utf8":"world"}]},'
                    '{"tStartMs":2500,"dDurationMs":1500,"segs":[{"utf8":"second line"}]}'
                    "]}"
                ),
                "segments": ["hello world", "second line"],
                "call_count": 2,
            },
            {
                "name": "watch page caption fallback",
                "url": f"https://youtu.be/{_VIDEO_ID}",
                "track_list": "",
                "watch_page": _WATCH_PAGE,
                "events": '{"events":[{"tStartMs":0,"dDurationMs":2000,"segs":[{"utf8":"fallback caption"}]}]}',
                "segments": ["fallback caption"],
                "call_count": 3,
            },
        )
        for case in cases:
            with self.subTest(case["name"]):
                calls: list[str] = []

                def fake_fetch(url: str, timeout_seconds: float, case: dict = case) -> str:
                    calls.append(url)
                    if "type=list" in url:
                        return case["track_list"]
                    if case["watch_page"] is not None and "watch?" in url:
                        return case["watch_page"]
                    return case["events"]

                response = await YouTubeTranscriptClient(fetch_text=fake_fetch).get_transcript(url=case["url"])

                self.assertEqual(case["segments"], [segment.text for segment in response.segments])
                self.assertEqual(case["call_count"], len(calls))
                if case["watch_page"] is None:
                    self.assertEqual(_VIDEO_ID, response.video_id)
                    self.assertEqual("en", response.language_code)
                    self.assertIn("lang=en", calls[1])
                else:
                    self.assertEqual("English", response.language_name)
                    self.assertEqual("https://example.com/caption?lang=en&fmt=json3", calls[2])

    async def test_disabled_client_raises(self) -> None:
        client = YouTubeTranscriptClient(enabled=False, fetch_text=lambda _url, _timeout: "")

        with self.assertRaises(YouTubeTranscriptDisabledError):
            await client.get_transcript(url=f"https://youtu.be/{_VIDEO_ID}")


class YouTubeUrlParsingTests(unittest.TestCase):
    def test_extract_youtube_video_id_accepts_common_url_shapes(self) -> None:
        cases = (
            (f"https://youtu.be/{_VIDEO_ID}", _VIDEO_ID),
            (f"https://www.youtube.com/shorts/{_VIDEO_ID}", _VIDEO_ID),
            (f"https://www.youtube.com/embed/{_VIDEO_ID}", _VIDEO_ID),
            (f"https://example.com/watch?v={_VIDEO_ID}", None),
        )
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(expected, extract_youtube_video_id(url))


class YouTubeTranscriptFormattingTests(unittest.TestCase):
    def test_formatters(self) -> None:
        cases = (
            (
                "query focus",
                lambda: format_youtube_transcript_message(
                    _response(
                        [_segment(0, "intro"), _segment(2, "deep learning section"), _segment(4, "details")],
                        is_generated=True,
                    ),
                    query="deep learning",
                    max_chars=2000,
                ),
                ("track: auto-generated", "Focus: deep learning", "[0:00] intro deep learning section details"),
                (),
                None,
            ),
            (
                "summary input cap",
                lambda: format_youtube_transcript_for_summary(
                    _response([_segment(0, "a" * 800), _segment(2, "b" * 800)]),
                    max_chars=1000,
                ),
                ("[truncated]",),
                (),
                1015,
            ),
            (
                "summary message omits raw segments",
                lambda: format_youtube_transcript_summary_message(
                    _response([_segment(0, "raw line")]),
                    summary="Compact summary only.",
                    query="topic",
                ),
                ("YouTube transcript summary for:", "Focus: topic", "Compact summary only."),
                ("raw line",),
                None,
            ),
        )
        for name, render, present, absent, max_len in cases:
            with self.subTest(name):
                formatted = render()
                for fragment in present:
                    self.assertIn(fragment, formatted)
                for fragment in absent:
                    self.assertNotIn(fragment, formatted)
                if max_len is not None:
                    self.assertLessEqual(len(formatted), max_len)


if __name__ == "__main__":
    unittest.main()
