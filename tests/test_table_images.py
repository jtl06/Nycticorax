import unittest
from io import BytesIO

from PIL import Image

from nycti.table_images import _clean_cell, extract_markdown_tables_as_images, render_markdown_table_image

# name, cell, expected cleaned text
CLEAN_CELL_CASES = (
    ("markdown_and_citation", "**Alphabet (Google)** citeturn0search0 ", "Alphabet (Google)"),
    ("private_use_spacing", "Netincome per employee (202425)", "Net income per employee (2024 25)"),
    ("division_and_approx", "1.1 M ÷ $37 ≈ 29,730 shares", "1.1 M / $37 ~ 29,730 shares"),
    ("multiply_and_narrow_space", "29,730 × $1,562 ≈ $46.9 M", "29,730 x $1,562 ~ $46.9 M"),
    ("hyphen_and_arrow", "down $16.55 (‑2.78 %) → after-hours", "down $16.55 (-2.78 %) -> after-hours"),
)

# name, table lines, (min width, max width or None), (min height, max height or None)
RENDER_CASES = (
    ("wraps_long_cells", [
        "| Company | EBITDA (2024) | Employees (end 2024) |",
        "| --- | --- | --- |",
        "| **Meta Platforms** | Not disclosed in the sources consulted; filing reports operating income instead. | 74,067 employees (10% YoY increase) |",
        "| **Alphabet (Google)** | **$127.7B** annual EBITDA | 183,323 employees (0.45% YoY increase) |",
    ], (600, None), (90, 220)),
    ("finance_table_readable", [
        "| Investment style | Approx. $1.1 M exposure | Result by May 2026 |",
        "| --- | --- | --- |",
        "| Buy the stock outright | 1.1 M ÷ $37 ≈ 29,730 shares | 29,730 × $1,562 ≈ $46.9 M |",
        "| 2:1 margin (borrow equal amount) | $2.2 M buying power ≈ 59,460 shares | 59,460 × $1,562 ≈ $93.8 M |",
    ], (700, 1200), (120, None)),
)


class TableImageTests(unittest.TestCase):
    def test_extract_markdown_tables_as_images(self) -> None:
        table = "| Name | Value |"
        with self.subTest("replaces_table_with_attachment_marker"):
            result = extract_markdown_tables_as_images(f"here\n\n{table}\n| --- | ---: |\n| A | 123 |\n\ndone")
            self.assertIn("[attached table image: table-1.png]", result.text)
            self.assertNotIn(table, result.text)
            self.assertEqual(len(result.images), 1)
            self.assertEqual(result.images[0].filename, "table-1.png")
            self.assertTrue(result.images[0].data.startswith(b"\x89PNG"))
        with self.subTest("ignores_code_fences"):
            result = extract_markdown_tables_as_images(f"```text\n{table}\n| --- | --- |\n| A | 123 |\n```")
            self.assertEqual(result.images, [])
            self.assertIn(table, result.text)

    def test_clean_cell_normalizes_markdown_citations_and_symbols(self) -> None:
        for name, cell, expected in CLEAN_CELL_CASES:
            with self.subTest(name):
                self.assertEqual(_clean_cell(cell), expected)

    def test_render_markdown_table_image_stays_readable(self) -> None:
        for name, lines, (min_width, max_width), (min_height, max_height) in RENDER_CASES:
            with self.subTest(name):
                with Image.open(BytesIO(render_markdown_table_image(lines).data)) as rendered:
                    self.assertGreaterEqual(rendered.width, min_width)
                    self.assertGreaterEqual(rendered.height, min_height)
                    if max_width is not None:
                        self.assertLess(rendered.width, max_width)
                    if max_height is not None:
                        self.assertLess(rendered.height, max_height)


if __name__ == "__main__":
    unittest.main()
