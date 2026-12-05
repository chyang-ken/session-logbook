#!/usr/bin/env python3
"""Build the self-contained standalone `agent-session-search` Skill package.

This script turns the repository's CLI and source adapters into a standalone,
zero-dependency Skill directory (and zip archive by default) that works without
installing the full Session Logbook project or web dashboard.

Usage:
    python3 scripts/build_standalone_skill.py
    python3 scripts/build_standalone_skill.py --output dist --no-zip
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

SKILL_NAME = "agent-session-search"
REQUIRED_REPO_FILES = ("session_logbook_cli.py", "server.py", "LICENSE")
TEMPLATE_FILES = (
    "SKILL.md",
    "scripts/session_logbook.py",
    "references/raw-log-guide.md",
)
IGNORED_NAMES = {"__pycache__", ".DS_Store"}


def _git_output(repo: Path, args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return proc.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _write_version_file(repo: Path, dest: Path) -> None:
    rev = _git_output(repo, ["rev-parse", "HEAD"]) or "unknown"
    dirty = _git_output(
        repo,
        [
            "status",
            "--porcelain",
            "--",
            "session_logbook_cli.py",
            "server.py",
            "sources",
            f"packaging/{SKILL_NAME}",
        ],
    )
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [f"source_commit={rev}"]
    if dirty:
        lines.append("source_has_uncommitted_changes=yes")
    lines.append(f"built_at={built_at}")
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _ignore_junk(_directory: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name in IGNORED_NAMES or name.endswith((".pyc", ".pyo"))
    }


def _smoke_test(skill_dir: Path, python_exe: str) -> None:
    runner = skill_dir / "scripts" / "session_logbook.py"
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # Run from the skill directory (completely outside the repo root) so any
    # accidental import of the parent checkout fails loudly.
    proc = subprocess.run(
        [python_exe, str(runner), "--help"],
        cwd=skill_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Standalone skill smoke test failed (exit {proc.returncode}):\n"
            f"{proc.stderr or proc.stdout}"
        )


def _create_zip(skill_dir: Path, zip_path: Path) -> None:
    tmp_zip = zip_path.with_suffix(zip_path.suffix + ".tmp")
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(skill_dir.rglob("*")):
                if file_path.is_dir():
                    continue
                arcname = Path(SKILL_NAME) / file_path.relative_to(skill_dir)
                zf.write(file_path, arcname.as_posix())
        tmp_zip.replace(zip_path)
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink()


def build_standalone_skill(
    repo: Path,
    output_dir: Path,
    *,
    make_zip: bool = True,
    python_exe: str = sys.executable,
) -> tuple[Path, Path | None]:
    repo = repo.resolve()
    template_dir = repo / "packaging" / SKILL_NAME
    if not template_dir.is_dir():
        raise FileNotFoundError(f"Missing standalone template directory: {template_dir}")

    for rel in TEMPLATE_FILES:
        if not (template_dir / rel).is_file():
            raise FileNotFoundError(f"Missing template file: {template_dir / rel}")
    for rel in REQUIRED_REPO_FILES:
        if not (repo / rel).is_file():
            raise FileNotFoundError(f"Missing repository file: {repo / rel}")
    sources_dir = repo / "sources"
    if not sources_dir.is_dir():
        raise FileNotFoundError(f"Missing repository sources directory: {sources_dir}")

    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    target_dir = output_dir / SKILL_NAME
    zip_path = output_dir / f"{SKILL_NAME}.zip" if make_zip else None

    with tempfile.TemporaryDirectory(prefix=f"{SKILL_NAME}-build-") as tmp_root:
        staged = Path(tmp_root) / SKILL_NAME
        staged.mkdir(parents=True)

        for rel in TEMPLATE_FILES:
            src = template_dir / rel
            dst = staged / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        vendor_dir = staged / "vendor" / "logbook"
        vendor_dir.mkdir(parents=True)
        for rel in REQUIRED_REPO_FILES:
            shutil.copy2(repo / rel, vendor_dir / rel)
        shutil.copytree(sources_dir, vendor_dir / "sources", ignore=_ignore_junk)
        _write_version_file(repo, vendor_dir / "VERSION")

        _smoke_test(staged, python_exe)

        if target_dir.exists():
            shutil.rmtree(target_dir)
        shutil.copytree(staged, target_dir)

        if zip_path is not None:
            _create_zip(target_dir, zip_path)

    return target_dir, zip_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Build the self-contained standalone `{SKILL_NAME}` Skill package."
    )
    parser.add_argument(
        "--repo",
        default=str(Path(__file__).resolve().parents[1]),
        help="Session Logbook repository root. Defaults to this script's parent repo.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output directory for the built skill folder and zip. Defaults to <repo>/dist.",
    )
    parser.add_argument(
        "--no-zip",
        action="store_true",
        help="Build only the directory without creating a .zip archive.",
    )
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    output_dir = Path(args.output).resolve() if args.output else (repo / "dist")
    skill_dir, zip_path = build_standalone_skill(
        repo,
        output_dir,
        make_zip=not args.no_zip,
    )
    print(f"Built standalone skill: {skill_dir}")
    if zip_path is not None:
        print(f"Built standalone archive: {zip_path}")
    print((skill_dir / "vendor" / "logbook" / "VERSION").read_text(encoding="utf-8").strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
