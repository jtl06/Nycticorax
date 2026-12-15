import unittest

from nycti.timezones import DEFAULT_TIMEZONE_NAME, canonicalize_timezone_name, resolve_timezone_name


class TimezoneTests(unittest.TestCase):
    def test_canonicalize_timezone_name(self) -> None:
        for name, raw, expected in (
            ("pst maps to pacific", "PST", DEFAULT_TIMEZONE_NAME),
            ("iana name accepted", "UTC", "UTC"),
        ):
            with self.subTest(case=name):
                self.assertEqual(canonicalize_timezone_name(raw), expected)

    def test_resolve_timezone_name_falls_back_to_default(self) -> None:
        self.assertEqual(resolve_timezone_name("not-a-real-zone"), DEFAULT_TIMEZONE_NAME)


if __name__ == "__main__":
    unittest.main()
