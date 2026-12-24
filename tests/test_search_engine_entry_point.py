"""Search has one engine: sources/search_engine.py. Nothing else may match messages.

Search used to be written several times over (the dashboard, the Agent CLI, Pi and Devin
each read and matched sessions their own way), so a rule fixed in one copy stayed broken
in the others. These checks keep a second copy from growing back: a new surface or source
asks the engine, and only says which files to search and how to show a hit.
"""
import re
import unittest
from pathlib import Path
import tests  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
FILES = [ROOT / "server.py", ROOT / "session_logbook_cli.py", *sorted((ROOT / "sources").glob("*.py"))]
ENGINE = {"sources/search_engine.py", "sources/markdown_plain.py"}

CHECKS = {
    # Deciding whether a message holds a term.
    "matches message text": (re.compile(r"markdown_plain\.Text\(|\bText\(\s*(?:message|text|msg)"), ENGINE),
    # Deciding what a record's message is: the per-record rule lives in search_text.
    "decides what a record's message is": (
        re.compile(r"\b(?:human_turn_words|assistant_search_words)\("),
        {"sources/search_text.py", "sources/claude_text.py", "sources/anchored_transcript.py",
         "sources/claude_messages.py"}),
    # A source keeping its own search function.
    "defines its own search": (re.compile(r"^def search\("), set()),
}


class SearchEngineEntryPointTests(unittest.TestCase):
    def test_nothing_but_the_engine_matches_messages(self):
        offenders = []
        for path in FILES:
            rel = path.relative_to(ROOT).as_posix()
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip().startswith("#"):
                    continue
                for what, (pattern, allowed) in CHECKS.items():
                    if rel not in allowed and pattern.search(line):
                        offenders.append(f"{rel}:{number} {what}: {line.strip()}")
        self.assertEqual(offenders, [], "ask sources/search_engine.py instead:\n" + "\n".join(offenders))

    def test_both_surfaces_read_through_the_engine(self):
        for rel, needle in (("server.py", "search_engine.messages("), ("server.py", "search_engine.scan("),
                            ("session_logbook_cli.py", "search_engine.messages("),
                            ("session_logbook_cli.py", "search_engine.scan(")):
            with self.subTest(file=rel, call=needle):
                self.assertIn(needle, (ROOT / rel).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
