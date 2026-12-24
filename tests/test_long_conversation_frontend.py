"""Run the reader's long-conversation helpers against the vendored marked build."""
from pathlib import Path
import shutil
import subprocess
import unittest
import tests  # noqa: F401


class LongConversationFrontendTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for frontend behavior tests")
    def test_long_conversation_helpers(self):
        result = subprocess.run(
            [shutil.which("node"), str(Path(__file__).with_name("long_conversation_test.js"))],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
