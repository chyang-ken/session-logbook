"""Every test process runs in a throwaway home folder.

The dashboard keeps what a person cannot reconstruct (stars, titles, notes) under their
home, and the code resolves those paths when its modules load. Patching the paths test by
test is not enough: anything that outlives a test, or a path nobody thought to patch,
reaches the real files. So each test module starts with `import tests`, before it imports
any project code, and from then on "home" is a temporary folder, for child processes too.
`tests/test_isolation.py` fails for a module that forgets.
"""
import os
import shutil
import subprocess
import sys
import tempfile
from http.server import ThreadingHTTPServer
from pathlib import Path

REAL_HOME = Path.home()

_loaded = [name for name in sys.modules
           if name in ("server", "session_logbook_cli") or name.split(".")[0] == "sources"]
if _loaded:
    raise ImportError(f"import tests before project code; already loaded: {_loaded}")

# Node may be a launcher that looks up its versions under the home folder.
if shutil.which("node"):
    _node = subprocess.run(["node", "-p", "process.execPath"], capture_output=True, text=True)
    if _node.returncode == 0:
        os.environ["PATH"] = os.path.dirname(_node.stdout.strip()) + os.pathsep + os.environ["PATH"]

_home = tempfile.TemporaryDirectory(prefix="logbook-test-home-", ignore_cleanup_errors=True) \
    if sys.version_info >= (3, 10) else tempfile.TemporaryDirectory(prefix="logbook-test-home-")
os.environ["HOME"] = os.environ["USERPROFILE"] = os.path.realpath(_home.name)
# These name data or state folders directly, past the home folder.
for _name in list(os.environ):
    if _name.startswith("SESSION_LOGBOOK_") or _name in (
            "CODEX_HOME", "KIMI_CODE_HOME", "PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR",
            "DEVIN_DATA_DIR", "XDG_DATA_HOME"):
        del os.environ[_name]


class HandlerServer(ThreadingHTTPServer):
    """An HTTP server whose `server_close()` waits for requests still being handled.

    The standard class abandons them. A request slower than its test then runs on after the
    test's patches are gone, and saves into whatever the unpatched paths name.
    """
    daemon_threads = False
