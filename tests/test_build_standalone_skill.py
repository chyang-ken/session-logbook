"""Tests for building the self-contained standalone `agent-session-search` Skill."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import tests  # noqa: E402,F401
import build_standalone_skill  # noqa: E402


class TestBuildStandaloneSkill(unittest.TestCase):
    def test_build_directory_and_zip_are_self_contained(self) -> None:
        with tempfile.TemporaryDirectory(prefix="standalone-skill-test-") as tmp:
            out_dir = Path(tmp) / "out"
            skill_dir, zip_path = build_standalone_skill.build_standalone_skill(
                REPO_ROOT,
                out_dir,
                make_zip=True,
                python_exe=sys.executable,
            )

            self.assertEqual(skill_dir, out_dir.resolve() / "agent-session-search")
            self.assertEqual(zip_path, out_dir.resolve() / "agent-session-search.zip")
            self.assertTrue(skill_dir.is_dir())
            self.assertIsNotNone(zip_path)
            assert zip_path is not None
            self.assertTrue(zip_path.is_file())

            expected_files = [
                "SKILL.md",
                "scripts/session_logbook.py",
                "references/raw-log-guide.md",
                "vendor/logbook/session_logbook_cli.py",
                "vendor/logbook/server.py",
                "vendor/logbook/LICENSE",
                "vendor/logbook/VERSION",
                "vendor/logbook/sources/__init__.py",
                "vendor/logbook/sources/codex.py",
            ]
            for rel in expected_files:
                self.assertTrue((skill_dir / rel).is_file(), f"Missing built file: {rel}")

            version_text = (skill_dir / "vendor" / "logbook" / "VERSION").read_text(encoding="utf-8")
            self.assertIn("source_commit=", version_text)
            self.assertIn("built_at=", version_text)

            with zipfile.ZipFile(zip_path) as zf:
                names = set(zf.namelist())
                for rel in expected_files:
                    self.assertIn(f"agent-session-search/{rel}", names)
                for name in names:
                    self.assertNotIn("__pycache__", name)
                    self.assertFalse(name.endswith(".pyc"))

            # Verify the built package can read a synthetic Codex session from an
            # isolated directory completely detached from the repository.
            synthetic_log = Path(tmp) / "rollout-2026-01-02T03-04-05-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.jsonl"
            records = [
                {
                    "timestamp": "2026-01-02T03:04:05.000Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                        "cwd": "/Users/alice/my-app",
                        "originator": "codex_cli_rs",
                    },
                },
                {
                    "timestamp": "2026-01-02T03:04:06.000Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Summarize the deployment checklist."}],
                    },
                },
                {
                    "timestamp": "2026-01-02T03:04:07.000Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Checklist verified."}],
                    },
                },
            ]
            synthetic_log.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n",
                encoding="utf-8",
            )

            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["SESSION_LOGBOOK_HISTORY_INDEX"] = "off"
            env["SESSION_LOGBOOK_EVENTS"] = str(Path(tmp) / "events.sqlite3")
            proc = subprocess.run(
                [sys.executable, str(skill_dir / "scripts" / "session_logbook.py"), "context", str(synthetic_log)],
                cwd=tmp,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Summarize the deployment checklist.", proc.stdout)
            self.assertIn("Checklist verified.", proc.stdout)

    def test_no_zip_option(self) -> None:
        with tempfile.TemporaryDirectory(prefix="standalone-skill-nozip-") as tmp:
            out_dir = Path(tmp) / "out"
            skill_dir, zip_path = build_standalone_skill.build_standalone_skill(
                REPO_ROOT,
                out_dir,
                make_zip=False,
                python_exe=sys.executable,
            )
            self.assertTrue(skill_dir.is_dir())
            self.assertIsNone(zip_path)
            self.assertFalse((out_dir / "agent-session-search.zip").exists())


if __name__ == "__main__":
    unittest.main()
