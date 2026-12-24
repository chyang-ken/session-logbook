"""Search must survive a session file with a line that is valid JSON but not a record.

2026-11-28: one such line (a bare number) made `search` crash with
AttributeError in _message_from_row, so the whole query returned nothing.
"""
import json
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
import session_logbook_cli as cli


class DamagedLineTest(unittest.TestCase):
    def test_non_object_lines_are_skipped(self):
        rows = [
            {"type": "user", "message": {"role": "user", "content": "first words"}},
            7,
            [1, 2],
            "text",
            {"type": "user", "message": {"role": "user", "content": "second words"}},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "s.jsonl"
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            texts = [text for _, role, text in cli.iter_messages(path, "claude") if role == "user"]
        self.assertTrue(any("first words" in t for t in texts))
        self.assertTrue(any("second words" in t for t in texts))


if __name__ == "__main__":
    unittest.main()
