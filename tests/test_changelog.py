from typing import Any
import unittest

from nycti.changelog import build_changelog_announcement
from nycti.config import Settings

FULL = "# Changelog\n\n- shipped reminders"
UPDATED = "# Changelog\n\n- added help pages\n- shipped reminders"
GIT_SUBJECT = "fix: startup reminders"

# name, previous_snapshot, changelog, subject, sha, expected (None or dict of announcement checks)
ANNOUNCEMENT_CASES: tuple[tuple[str, str | None, str | None, str | None, str | None, dict[str, Any] | None], ...] = (
    ("full_markdown_without_previous", None, FULL, None, "fcdb209",
     {"fingerprint": "fcdb209", "snapshot": FULL, "contains": ("# Changelog", "shipped reminders")}),
    ("only_new_markdown_lines", FULL, UPDATED, None, "ba9ca95",
     {"fingerprint": "ba9ca95", "snapshot": UPDATED, "content": "- added help pages"}),
    ("unchanged_markdown", FULL, FULL, None, "fcdb209", None),
    ("git_reader_fallback", None, None, GIT_SUBJECT, "abcd123",
     {"fingerprint": "abcd123", "snapshot": "<content>", "contains": (GIT_SUBJECT,)}),
    ("git_fallback_matches_previous", "changelog: fix: startup reminders\nversion: `abcd123`",
     None, GIT_SUBJECT, "abcd123", None),
    ("no_markdown_or_git", None, None, None, None, None),
)


class ChangelogTests(unittest.TestCase):
    def test_build_changelog_announcement_cases(self) -> None:
        settings = Settings.from_env({
            "DISCORD_TOKEN": "discord-token", "OPENAI_API_KEY": "openai-key", "DATABASE_URL": "sqlite:///tmp.db",
        })
        for name, previous, changelog, subject, sha, expected in ANNOUNCEMENT_CASES:
            with self.subTest(name):
                kwargs: dict[str, Any] = {"previous_snapshot": previous} if previous is not None else {}
                if changelog is None:
                    kwargs["commit_subject_reader"] = lambda subject=subject: subject
                announcement = build_changelog_announcement(
                    settings, changelog_reader=lambda changelog=changelog: changelog,
                    commit_sha_reader=lambda sha=sha: sha, **kwargs,
                )
                if expected is None:
                    self.assertIsNone(announcement)
                    continue
                assert announcement is not None
                self.assertEqual(expected["fingerprint"], announcement.fingerprint)
                snapshot = announcement.content if expected["snapshot"] == "<content>" else expected["snapshot"]
                self.assertEqual(snapshot, announcement.snapshot)
                if "content" in expected:
                    self.assertEqual(expected["content"], announcement.content)
                for fragment in expected.get("contains", ()):
                    self.assertIn(fragment, announcement.content)


if __name__ == "__main__":
    unittest.main()
