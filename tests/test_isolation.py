"""No test may reach the real state folder of the person running it."""
import ast
import os
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import tests
import server
from sources import (antigravity, claude_desktop, codex, devin, history_index, kimi,
                     pi, runtime_events)

TESTS = Path(__file__).resolve().parent
PROJECT = {"server", "session_logbook_cli", "sources"}


class IsolationTests(unittest.TestCase):
    def test_every_module_isolates_itself_before_project_code(self):
        late = []
        for path in sorted(TESTS.glob("test_*.py")):
            names = []
            for node in ast.parse(path.read_text(encoding="utf-8")).body:
                if isinstance(node, ast.Import):
                    names += [alias.name.split(".")[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names.append((node.module or "").split(".")[0])
            first_project = min((names.index(n) for n in PROJECT if n in names), default=len(names))
            if "tests" not in names[:first_project]:
                late.append(path.name)
        self.assertEqual(late, [], "add `import tests` before the first project import")

    def test_no_state_or_source_path_is_in_the_real_home(self):
        self.assertNotEqual(Path.home(), tests.REAL_HOME)
        repo = TESTS.parent
        found = {f"{module.__name__}.{name}": value
                 for module in (server, antigravity, claude_desktop, codex, devin, kimi, pi, runtime_events)
                 for name, value in vars(module).items() if isinstance(value, Path)}
        found["history index"] = history_index.index_path()
        self.assertIn("server.STATE_FILE", found)
        home = Path(os.environ["HOME"])
        outside = {name: str(path) for name, path in found.items()
                   if path and path.is_absolute() and home not in path.parents
                   and path != repo and repo not in path.parents}
        self.assertEqual(outside, {})

    def test_only_the_waiting_server_is_used(self):
        users = [path.name for path in sorted(TESTS.glob("test_*.py"))
                 if path != Path(__file__).resolve() and "ThreadingHTTPServer(" in path.read_text(encoding="utf-8")]
        self.assertEqual(users, [], "use tests.HandlerServer")

    def test_closing_the_server_waits_for_a_slow_request(self):
        started, done = threading.Event(), []

        class Slow(BaseHTTPRequestHandler):
            def do_GET(self):
                started.set()
                time.sleep(1.5)  # longer than shutdown() itself can take
                done.append(True)

            def log_message(self, *args):
                pass

        httpd = tests.HandlerServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        with self.assertRaises(OSError):
            urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/", timeout=0.05)
        self.assertTrue(started.wait(5))
        httpd.shutdown()
        httpd.server_close()
        self.assertEqual(done, [True])


if __name__ == "__main__":
    unittest.main()
