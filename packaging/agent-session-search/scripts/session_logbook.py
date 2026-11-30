#!/usr/bin/env python3
"""Run the bundled Session Logbook CLI without requiring the full repository."""

from pathlib import Path
import sys

if sys.version_info < (3, 9):
    sys.exit(
        "session_logbook.py requires Python 3.9+; "
        "fall back to references/raw-log-guide.md to read raw session logs by hand."
    )

VENDOR = Path(__file__).resolve().parents[1] / "vendor" / "logbook"
sys.dont_write_bytecode = True
sys.path.insert(0, str(VENDOR))

from session_logbook_cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
