"""Timeline batching in the dashboard: run the shipped code from ``index.html`` under Node."""
from pathlib import Path
import shutil
import subprocess
import unittest
import tests  # noqa: F401


class TimelineBatchFrontendTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for frontend behavior tests")
    def test_timeline_draws_the_newest_batch_first(self):
        result = subprocess.run(
            [shutil.which("node"), str(Path(__file__).with_name("timeline_batch_frontend_test.js"))],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
