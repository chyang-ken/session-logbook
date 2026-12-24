"""Search ignores Markdown syntax the same way in Python and in the page.

tests/markdown_plain_cases.json is one table of (text, needle, found); this runs it through
sources/markdown_plain.Text.has, and tests/markdown_plain_frontend_test.js runs it through
index.html's hasIgnoringMarkdown (reader find, branch find).
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

import tests  # noqa: F401
from sources.markdown_plain import Text

CASES = json.loads((Path(__file__).with_name("markdown_plain_cases.json")).read_text(encoding="utf-8"))["cases"]


class SharedCaseTableTests(unittest.TestCase):
    def test_python_matcher(self):
        for text, needle, expected in CASES:
            with self.subTest(text=text, needle=needle):
                self.assertEqual(Text(text).has(needle), expected)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for frontend behavior tests")
    def test_page_matcher(self):
        result = subprocess.run(
            [shutil.which("node"), str(Path(__file__).with_name("markdown_plain_frontend_test.js"))],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
